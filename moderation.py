"""Модератор чата: правила, предупреждения, мут и бан, фильтры, приветствие.

Работает только в группах. Команды для админов чата (и владельца бота); /rules и /report доступны всем.
Боту нужны права админа: удалять сообщения, ограничивать и банить участников.
Настройки хранятся в файле MOD_FILE (по умолчанию moderation.json). На бесплатном Render
файлы пропадают при каждом деплое: подключи диск или заново задай /setrules.
"""
import collections
import html
import json
import logging
import os
import re
import threading
import time

from core import is_owner, me, safe, tg

log = logging.getLogger("bot")

MOD_FILE = os.environ.get("MOD_FILE", "moderation.json")
ANONYMOUS_ADMIN = 1087968824  # «GroupAnonymousBot»: так пишет админ, скрывший себя
ADMIN_CACHE_TTL = 60
FLOOD_MUTE = 600
PUNISH_MUTE = 24 * 3600

DEFAULT_RULES = ("1. Уважайте друг друга: без оскорблений, травли и унижений.\n"
                 "2. Без спама, флуда и рекламы.\n"
                 "3. Ссылки и пересылки только с разрешения админов.\n"
                 "4. Без 18+, насилия и запрещённого контента.\n"
                 "5. Слушайте админов. За нарушения: предупреждение, потом мут или бан.")
DEFAULT_WELCOME = "Привет, {name}! Добро пожаловать в «{chat}».\nПрочитай правила: /rules"
DEFAULTS = {"rules": "", "welcome": True, "welcome_text": "", "links": False, "flood": False, "forwards": False,
            "words": [], "clean": False, "warn_limit": 3, "warn_action": "mute", "flood_n": 6, "flood_sec": 8}

# команда -> настройка-переключатель
TOGGLES = {"/antilink": "links", "/antiflood": "flood", "/antiforward": "forwards",
           "/welcome": "welcome", "/cleanservice": "clean"}
TOGGLE_NAMES = {"links": "Удаление ссылок", "flood": "Защита от флуда", "forwards": "Удаление пересылок",
                "welcome": "Приветствие новичков", "clean": "Уборка служебных сообщений о входе и выходе"}
ADMIN_COMMANDS = {"/warn", "/unwarn", "/mute", "/unmute", "/ban", "/unban", "/kick", "/del", "/setrules",
                  "/clearrules", "/setwelcome", "/warnlimit", "/warnaction", "/addword", "/delword", "/words",
                  "/modsettings", "/floodlimit", *TOGGLES}
PUBLIC_COMMANDS = {"/rules", "/report", "/warns", "/modhelp"}
COMMANDS = ADMIN_COMMANDS | PUBLIC_COMMANDS

MENU_ALL = [("rules", "правила чата"), ("report", "пожаловаться на сообщение (ответом)"), ("warns", "мои предупреждения"),
            ("mafia", "сыграть в мафию"), ("voice", "озвучить текст голосом"), ("event", "ивент")]
MENU_ADMIN = MENU_ALL + [("warn", "предупреждение (ответом)"), ("mute", "мут: /mute 30м причина"),
                         ("unmute", "снять мут"), ("ban", "бан"), ("unban", "разбан"), ("kick", "выгнать"),
                         ("del", "удалить сообщение (ответом)"), ("modsettings", "настройки модерации"),
                         ("modhelp", "команды модератора")]

lock = threading.RLock()
data = {"chats": {}, "warns": {}}
extra_rank = None  # подставляет iris.py: функция (chat_id, user_id) -> ранг модератора, выданный ботом
admin_cache = {}  # (chat_id, user_id) -> (когда проверили, админ ли)
flood = collections.defaultdict(collections.deque)  # (chat_id, user_id) -> время сообщений


# =====================  ХРАНЕНИЕ  =====================

def load():
    try:
        with open(MOD_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        with lock:
            data["chats"] = saved.get("chats", {})
            data["warns"] = saved.get("warns", {})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Настройки модерации не прочитаны: %s", safe(e))


def save():
    try:
        with lock:
            payload = json.dumps(data, ensure_ascii=False)
        tmp = MOD_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, MOD_FILE)
    except OSError as e:
        log.warning("Настройки модерации не сохранены: %s", safe(e))


def cfg(chat_id):
    with lock:
        saved = data["chats"].setdefault(str(chat_id), {})
        for key, value in DEFAULTS.items():
            saved.setdefault(key, list(value) if isinstance(value, list) else value)
        return saved


def set_cfg(chat_id, **values):
    with lock:
        cfg(chat_id).update(values)
    save()


load()


# =====================  ВСПОМОГАТЕЛЬНОЕ  =====================

def mention(user_id, name):
    return f'<a href="tg://user?id={user_id}">{html.escape(name or "участник")}</a>'


def full_name(user):
    return " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or user.get("username") or "участник"


def say(chat_id, text, reply_to=None):
    extra = {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}} if reply_to else {}
    try:
        tg("sendMessage", chat_id=chat_id, text=text[:4000], parse_mode="HTML", disable_web_page_preview=True, **extra)
    except Exception as e:
        log.warning("Модерация: сообщение не отправлено: %s", safe(e))


def delete(chat_id, message_id):
    try:
        tg("deleteMessage", chat_id=chat_id, message_id=message_id)
        return True
    except Exception as e:
        log.warning("Модерация: не удалил сообщение: %s", safe(e))
        return False


def is_admin(chat_id, user):
    """Админ чата, владелец бота или анонимный админ."""
    user_id = user.get("id")
    if user_id == ANONYMOUS_ADMIN:
        return True
    if is_owner(user):
        return True
    if extra_rank and extra_rank(chat_id, user_id) >= 1:
        return True
    key = (chat_id, user_id)
    cached = admin_cache.get(key)
    if cached and time.time() - cached[0] < ADMIN_CACHE_TTL:
        return cached[1]
    try:
        status = tg("getChatMember", chat_id=chat_id, user_id=user_id).get("status")
        result = status in ("administrator", "creator")
    except Exception as e:
        log.warning("Модерация: getChatMember: %s", safe(e))
        return False
    admin_cache[key] = (time.time(), result)
    return result


def explain(error):
    text = str(error)
    if "administrator of the chat" in text or "chat owner" in text or "user is an administrator" in text:
        return "Админов и создателя чата не трогаю."
    if "not enough rights" in text or "CHAT_ADMIN_REQUIRED" in text or "need to be" in text:
        return "Не хватает прав: сделай меня админом (удаление сообщений, ограничение и бан участников)."
    return "Не получилось: " + text.split(":")[-1].strip()[:120]


DURATION = re.compile(r"^\s*(\d+)\s*(сек\w*|с|s|мин\w*|м|m|час\w*|ч|h|дн\w*|ден\w*|сут\w*|д|d|нед\w*|w)?(?!\w)", re.I)
FOREVER = re.compile(r"^\s*(навсегда|навечно|forever|inf)\b", re.I)


def parse_duration(text, default):
    """(секунды или None = навсегда, остаток текста). Примеры: «30м», «2 часа», «1д», «навсегда»."""
    if FOREVER.match(text):
        return None, FOREVER.sub("", text, 1).strip()
    found = DURATION.match(text)
    if not found:
        return default, text.strip()
    number, unit = int(found.group(1)), (found.group(2) or "м").lower()
    factor = (1 if unit.startswith(("сек", "s")) or unit == "с" else
              3600 if unit.startswith(("час", "h", "ч")) else
              86400 if unit.startswith(("дн", "ден", "сут", "d", "д")) else
              604800 if unit.startswith(("нед", "w")) else 60)
    return max(30, number * factor), text[found.end():].strip()


def human(seconds):
    """«на 30 мин», «на 2 ч», «навсегда»."""
    if seconds is None:
        return "навсегда"
    for size, word in ((604800, "нед"), (86400, "дн"), (3600, "ч"), (60, "мин")):
        if seconds >= size:
            return f"на {seconds // size} {word}"
    return f"на {seconds} сек"


def target_of(msg, argument):
    """(id, имя, остаток аргумента). Цель: ответ на сообщение или числовой id."""
    reply = msg.get("reply_to_message")
    if reply and reply.get("from") and not reply.get("sender_chat"):
        user = reply["from"]
        return user["id"], full_name(user), argument, reply
    first, _, rest = argument.partition(" ")
    if first.lstrip("-").isdigit():
        return int(first), f"id {first}", rest.strip(), None
    return None, "", argument, None


def mute_rights(allow):
    names = ("can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos", "can_send_videos",
             "can_send_video_notes", "can_send_voice_notes", "can_send_polls", "can_send_other_messages",
             "can_add_web_page_previews")
    perms = {n: allow for n in names}
    perms.update(can_change_info=False, can_invite_users=allow, can_pin_messages=False)
    return perms


def restrict(chat_id, user_id, seconds):
    until = int(time.time() + seconds) if seconds else 0
    tg("restrictChatMember", chat_id=chat_id, user_id=user_id, permissions=mute_rights(False), until_date=until)


def unrestrict(chat_id, user_id):
    try:
        perms = tg("getChat", chat_id=chat_id).get("permissions") or mute_rights(True)
    except Exception:
        perms = mute_rights(True)
    tg("restrictChatMember", chat_id=chat_id, user_id=user_id, permissions=perms)


# =====================  ПРЕДУПРЕЖДЕНИЯ  =====================

def user_warns(chat_id, user_id):
    with lock:
        return data["warns"].setdefault(str(chat_id), {}).setdefault(str(user_id), [])


def add_warn(chat_id, user_id, name, reason, reply_to=None):
    """Добавляет предупреждение; при лимите наказывает. Возвращает текст для чата."""
    settings = cfg(chat_id)
    with lock:
        items = user_warns(chat_id, user_id)
        items.append({"reason": reason[:200], "time": int(time.time())})
        count = len(items)
    save()
    limit = max(1, int(settings["warn_limit"]))
    who = mention(user_id, name)
    text = f"⚠️ {who}: предупреждение {count}/{limit}" + (f"\nПричина: {html.escape(reason)}" if reason else "")
    if count < limit:
        return text
    with lock:
        user_warns(chat_id, user_id).clear()
    save()
    try:
        if settings["warn_action"] == "ban":
            tg("banChatMember", chat_id=chat_id, user_id=user_id)
            return text + "\n🔨 Лимит исчерпан: бан."
        restrict(chat_id, user_id, PUNISH_MUTE)
        return text + f"\n🔇 Лимит исчерпан: мут {human(PUNISH_MUTE)}."
    except Exception as e:
        return text + "\n" + explain(e)


# =====================  КОМАНДЫ  =====================

def modhelp():
    return ("<b>🛡 Модератор</b>\n"
            "Для всех: /rules, /report (ответом на сообщение), /warns\n\n"
            "<b>Для админов</b>\n"
            "• /warn [причина] · /unwarn · /warns — ответом на сообщение\n"
            "• /mute [время] [причина] · /unmute — «30м», «2ч», «1д», «навсегда»\n"
            "• /ban [причина] · /unban · /kick\n"
            "• /del — удалить сообщение, на которое ответили\n"
            "• /setrules текст · /clearrules — правила чата\n"
            "• /welcome on|off · /setwelcome текст ({name}, {chat}) — приветствие\n"
            "• /antilink · /antiflood · /antiforward · /cleanservice on|off — фильтры\n"
            "• /addword слово · /delword слово · /words — запрещённые слова\n"
            "• /warnlimit N · /warnaction mute|ban · /floodlimit N секунд\n"
            "• /modsettings — что сейчас включено\n\n"
            "Цель — ответ на сообщение или числовой id. Мне нужны права админа.")


def settings_text(chat_id):
    s = cfg(chat_id)
    on = lambda v: "вкл" if v else "выкл"
    return ("<b>⚙️ Настройки модерации</b>\n"
            f"• Приветствие: {on(s['welcome'])}\n• Ссылки удаляются: {on(s['links'])}\n"
            f"• Пересылки удаляются: {on(s['forwards'])}\n"
            f"• Защита от флуда: {on(s['flood'])} ({s['flood_n']} сообщений за {s['flood_sec']} сек → мут {human(FLOOD_MUTE)})\n"
            f"• Уборка сообщений о входе и выходе: {on(s['clean'])}\n"
            f"• Запрещённых слов: {len(s['words'])}\n"
            f"• Предупреждений до наказания: {s['warn_limit']}, наказание: {'бан' if s['warn_action'] == 'ban' else 'мут на сутки'}\n"
            f"• Правила: {'свои' if s['rules'] else 'стандартные'}")


def toggle(chat_id, key, argument):
    word = argument.strip().lower()
    if word in ("on", "вкл", "включи", "да", "1"):
        value = True
    elif word in ("off", "выкл", "выключи", "нет", "0"):
        value = False
    else:
        value = not cfg(chat_id)[key]
    set_cfg(chat_id, **{key: value})
    return f"{TOGGLE_NAMES[key]}: {'включено' if value else 'выключено'}."


def run_command(msg, command, argument):
    chat_id, user = msg["chat"]["id"], msg.get("from", {})
    mid = msg.get("message_id")
    if command == "/modhelp":
        return say(chat_id, modhelp(), mid)
    if command == "/rules":
        text = cfg(chat_id)["rules"] or DEFAULT_RULES
        return say(chat_id, "<b>📜 Правила чата</b>\n" + html.escape(text), mid)
    if command == "/report":
        reply = msg.get("reply_to_message")
        if not reply:
            return say(chat_id, "Ответь командой /report на сообщение, на которое жалуешься.", mid)
        try:
            admins = [a["user"] for a in tg("getChatAdministrators", chat_id=chat_id) if not a["user"].get("is_bot")][:5]
        except Exception:
            admins = []
        pings = " ".join(mention(a["id"], "админ") for a in admins)
        who = full_name(reply.get("from", {}))
        return say(chat_id, f"🚨 Жалоба от {mention(user.get('id'), full_name(user))} на сообщение {html.escape(who)}. {pings}",
                   reply["message_id"])
    if command == "/warns":
        reply = msg.get("reply_to_message")
        subject = reply["from"] if reply and reply.get("from") and is_admin(chat_id, user) else user
        items = user_warns(chat_id, subject["id"])
        limit = cfg(chat_id)["warn_limit"]
        lines = "\n".join(f"{i}. {html.escape(w['reason'] or 'без причины')}" for i, w in enumerate(items, 1))
        return say(chat_id, f"{mention(subject['id'], full_name(subject))}: предупреждений {len(items)}/{limit}"
                   + ("\n" + lines if lines else ""), mid)
    if not is_admin(chat_id, user):
        return say(chat_id, "Эта команда только для админов.", mid)
    if command in TOGGLES:
        return say(chat_id, toggle(chat_id, TOGGLES[command], argument), mid)
    if command == "/modsettings":
        return say(chat_id, settings_text(chat_id), mid)
    if command == "/setrules":
        if not argument:
            return say(chat_id, "Напиши так: /setrules 1. Первое правило\n2. Второе правило", mid)
        set_cfg(chat_id, rules=argument[:3000])
        return say(chat_id, "Правила сохранены. Посмотреть: /rules", mid)
    if command == "/clearrules":
        set_cfg(chat_id, rules="")
        return say(chat_id, "Вернул стандартные правила.", mid)
    if command == "/setwelcome":
        if not argument:
            return say(chat_id, "Напиши так: /setwelcome Привет, {name}! Добро пожаловать в «{chat}».", mid)
        set_cfg(chat_id, welcome_text=argument[:1000], welcome=True)
        return say(chat_id, "Приветствие сохранено и включено.", mid)
    if command == "/warnlimit":
        if not argument.strip().isdigit() or not 1 <= int(argument) <= 20:
            return say(chat_id, "Напиши число от 1 до 20: /warnlimit 3", mid)
        set_cfg(chat_id, warn_limit=int(argument))
        return say(chat_id, f"Наказание после {int(argument)} предупреждений.", mid)
    if command == "/warnaction":
        word = argument.strip().lower()
        if word not in ("mute", "ban", "мут", "бан"):
            return say(chat_id, "Напиши: /warnaction mute или /warnaction ban", mid)
        set_cfg(chat_id, warn_action="ban" if word in ("ban", "бан") else "mute")
        return say(chat_id, "Готово: наказание — " + ("бан." if word in ("ban", "бан") else "мут на сутки."), mid)
    if command == "/floodlimit":
        numbers = re.findall(r"\d+", argument)
        if len(numbers) != 2 or not (2 <= int(numbers[0]) <= 50 and 2 <= int(numbers[1]) <= 120):
            return say(chat_id, "Напиши два числа: сколько сообщений и за сколько секунд. Например: /floodlimit 6 8", mid)
        set_cfg(chat_id, flood_n=int(numbers[0]), flood_sec=int(numbers[1]))
        return say(chat_id, f"Флуд: больше {numbers[0]} сообщений за {numbers[1]} сек.", mid)
    if command in ("/addword", "/delword"):
        word = argument.strip().lower().replace("ё", "е")
        if not word or len(word) > 40:
            return say(chat_id, "Напиши слово: /addword слово", mid)
        words = list(cfg(chat_id)["words"])
        if command == "/addword" and word not in words:
            words.append(word)
        elif command == "/delword" and word in words:
            words.remove(word)
        set_cfg(chat_id, words=words[:200])
        delete(chat_id, mid)  # само слово в чате не оставляем
        return say(chat_id, f"Запрещённых слов: {len(words)}. Фильтр слов работает всегда, пока список не пуст.")
    if command == "/words":
        words = cfg(chat_id)["words"]
        return say(chat_id, "Запрещённые слова: " + (", ".join(html.escape(w) for w in words) if words else "список пуст"), mid)
    if command == "/del":
        reply = msg.get("reply_to_message")
        if not reply:
            return say(chat_id, "Ответь командой /del на сообщение, которое нужно удалить.", mid)
        ok = delete(chat_id, reply["message_id"])
        delete(chat_id, mid)
        return None if ok else say(chat_id, "Не смог удалить: нужны права админа на удаление сообщений.")
    # дальше команды над участником
    target, name, rest, reply = target_of(msg, argument)
    if target is None:
        return say(chat_id, "Ответь командой на сообщение участника или укажи его числовой id.", mid)
    if target == me.get("id"):
        return say(chat_id, "Себя не трогаю.", mid)
    if command not in ("/unmute", "/unban", "/unwarn") and (is_admin(chat_id, {"id": target}) or target == ANONYMOUS_ADMIN):
        return say(chat_id, "Админов и создателя чата не трогаю.", mid)
    try:
        if command == "/warn":
            return say(chat_id, add_warn(chat_id, target, name, rest))
        if command == "/unwarn":
            with lock:
                items = user_warns(chat_id, target)
                if items:
                    items.pop()
            save()
            return say(chat_id, f"Снял одно предупреждение с {mention(target, name)}. Осталось: {len(user_warns(chat_id, target))}.")
        if command == "/mute":
            seconds, reason = parse_duration(rest, 3600)
            restrict(chat_id, target, seconds)
            return say(chat_id, f"🔇 {mention(target, name)} в муте {human(seconds)}." + (f"\nПричина: {html.escape(reason)}" if reason else ""))
        if command == "/unmute":
            unrestrict(chat_id, target)
            return say(chat_id, f"🔊 {mention(target, name)} снова может писать.")
        if command == "/ban":
            tg("banChatMember", chat_id=chat_id, user_id=target)
            if reply:
                delete(chat_id, reply["message_id"])
            return say(chat_id, f"🔨 {mention(target, name)} забанен." + (f"\nПричина: {html.escape(rest)}" if rest else ""))
        if command == "/unban":
            tg("unbanChatMember", chat_id=chat_id, user_id=target, only_if_banned=True)
            return say(chat_id, f"✅ {mention(target, name)} разбанен: может вернуться по ссылке.")
        if command == "/kick":
            tg("banChatMember", chat_id=chat_id, user_id=target)
            tg("unbanChatMember", chat_id=chat_id, user_id=target, only_if_banned=True)
            return say(chat_id, f"👢 {mention(target, name)} выгнан (может вернуться по ссылке).")
    except Exception as e:
        return say(chat_id, explain(e), mid)


# =====================  ФИЛЬТРЫ  =====================

LINK_TEXT = re.compile(r"(https?://|www\.|t\.me/|(?<!\w)[\w-]+\.(?:com|ru|org|net|io|me|info|biz|xyz|рф)(?!\w))", re.I)


def has_link(msg):
    for key in ("entities", "caption_entities"):
        for entity in msg.get(key) or []:
            if entity.get("type") in ("url", "text_link"):
                return True
    return bool(LINK_TEXT.search(msg.get("text") or msg.get("caption") or ""))


def bad_word(settings, msg):
    text = (msg.get("text") or msg.get("caption") or "").lower().replace("ё", "е")
    for word in settings["words"]:
        if re.search(r"(?<!\w)" + re.escape(word), text):
            return word
    return None


def violation(msg, reason):
    chat_id, user = msg["chat"]["id"], msg["from"]
    delete(chat_id, msg["message_id"])
    say(chat_id, add_warn(chat_id, user["id"], full_name(user), reason))


def apply_filters(msg):
    """True, если сообщение нарушило правила и обработано."""
    chat_id, user = msg["chat"]["id"], msg["from"]
    settings = cfg(chat_id)
    if settings["forwards"] and (msg.get("forward_origin") or msg.get("forward_date")):
        violation(msg, "пересылки запрещены")
        return True
    if settings["links"] and has_link(msg):
        violation(msg, "ссылки запрещены")
        return True
    if settings["words"] and bad_word(settings, msg):
        violation(msg, "запрещённое слово")
        return True
    if settings["flood"]:
        key, now = (chat_id, user["id"]), time.time()
        times = flood[key]
        times.append(now)
        while times and now - times[0] > settings["flood_sec"]:
            times.popleft()
        if len(times) > settings["flood_n"]:
            times.clear()
            try:
                restrict(chat_id, user["id"], FLOOD_MUTE)
                say(chat_id, f"🔇 {mention(user['id'], full_name(user))}: флуд, мут {human(FLOOD_MUTE)}.")
            except Exception as e:
                log.warning("Модерация: флуд не остановлен: %s", safe(e))
            return True
    return False


def welcome(msg):
    chat_id = msg["chat"]["id"]
    settings = cfg(chat_id)
    if not settings["welcome"]:
        return
    for user in msg.get("new_chat_members", []):
        if user.get("is_bot"):
            continue
        template = settings["welcome_text"] or DEFAULT_WELCOME
        rules = html.escape(settings["rules"] or DEFAULT_RULES)
        text = (html.escape(template).replace("{name}", mention(user["id"], full_name(user)))
                .replace("{chat}", html.escape(msg["chat"].get("title", "чат"))).replace("{rules}", rules))
        say(chat_id, text + ("\n\n<b>Правила:</b>\n" + rules if settings["rules"] and "{rules}" not in template else ""))


COMMAND = re.compile(r"^/(\w+)(?:@(\w+))?(?:[ \t]+|\n|$)(.*)", re.S)


def parse(msg):
    found = COMMAND.match(msg.get("text") or "")
    if not found:
        return None, ""
    command, target, argument = found.groups()
    if target and target.lower() != me.get("username", "").lower():
        return None, ""
    return "/" + command.lower(), argument.strip()


def process(msg, edited=False):
    """True, если сообщение полностью обработано модератором и дальше его трогать не надо."""
    if msg["chat"]["type"] not in ("group", "supergroup"):
        return False
    try:
        if msg.get("new_chat_members") and not edited:
            welcome(msg)
        if (msg.get("new_chat_members") or msg.get("left_chat_member")) and cfg(msg["chat"]["id"])["clean"]:
            delete(msg["chat"]["id"], msg["message_id"])
            return True
        user = msg.get("from")
        if not user or user.get("is_bot") or msg.get("sender_chat") or msg.get("is_automatic_forward"):
            return False
        command, argument = parse(msg)
        if command in COMMANDS and not edited:
            run_command(msg, command, argument)
            return True
        settings = cfg(msg["chat"]["id"])
        if not (settings["links"] or settings["forwards"] or settings["words"] or settings["flood"]):
            return False  # фильтры выключены: лишних запросов к Telegram не делаем
        if is_admin(msg["chat"]["id"], user):
            return False
        return apply_filters(msg)
    except Exception as e:
        log.error("Модерация: %s", safe(e))
        return False


def register_menu():
    """Подсказки команд в Telegram: всем чатам, а админам расширенный список."""
    try:
        tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU_ALL],
           scope={"type": "all_group_chats"})
        tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU_ADMIN],
           scope={"type": "all_chat_administrators"})
    except Exception as e:
        log.warning("Меню модерации не установлено: %s", safe(e))
