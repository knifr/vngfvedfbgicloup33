"""Команды из «Iris | Чат-менеджера» (https://teletype.in/@iris_cm/commands), которые имеют смысл без его экономики.

Работает только в группах. Команды пишутся текстом с префиксом «!», «.» или «/» (по имени бота не вызываются:
так обращения к ИИ не путаются с командами). Команды со знаком (+модер, -смс, +ник) и несколько безопасных
(кто я, кто админ, пинг, да/нет в играх) работают и без префикса. Настройки и данные хранятся в IRIS_FILE (по умолчанию iris.json). На бесплатном Render файлы
стираются при деплое: подключи Disk и укажи IRIS_FILE=/data/iris.json.

Не перенесено (нужна внутренняя валюта, чужие базы или сторонние сервисы Ириса): ириски и чеки, биржа, VIP, антиспам-
и SCAM-базы, каталог, сетка чатов, инлайн-режим, бизнес-бот, триггеры, темы графиков.
"""
import calendar
import copy
import html
import json
import logging
import os
import random
import re
import threading
import time

import moderation
from core import TZ_OFFSET, is_owner, me, safe, tg
from moderation import ANONYMOUS_ADMIN, add_warn, delete, explain, full_name, human, mention, restrict, say, \
    unrestrict, user_warns

log = logging.getLogger("bot")

IRIS_FILE = os.environ.get("CLOUP_FILE") or os.environ.get("IRIS_FILE", "iris.json")
RANK_NAMES = {0: "участник", 1: "младший модератор", 2: "старший модератор", 3: "младший администратор",
              4: "старший администратор", 5: "создатель"}
DEFAULTS = {"users": {}, "ranks": {}, "rank_log": [], "dk": {}, "bans": {}, "mutes": {}, "rep": {}, "awards": {},
            "marks": [], "notes": {}, "clans": {}, "clubs": {}, "marriages": [], "timers": [], "outcome": {},
            "stats": {}, "seq": 0, "seqs": {}, "link": "", "saved_perms": None}

lock = threading.RLock()
data = {"chats": {}}
dirty = False
status_cache = {}  # (chat_id, user_id) -> (время, статус в Telegram)
games = {}  # chat_id -> дуэль или кубы в процессе (только в памяти)
polls = {}  # (chat_id, цель) -> голосование за бан
raffles = {}  # chat_id -> розыгрыш
proposals = {}  # chat_id -> предложение брака
last_plus = {}  # (chat_id, кто) -> время последней оценки репутации
purge_time = {}  # chat_id -> время последней чистки


# =====================  ХРАНЕНИЕ  =====================

def load():
    try:
        with open(IRIS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        with lock:
            data["chats"] = saved.get("chats", {})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Данные Ириса не прочитаны: %s", safe(e))


def save():
    global dirty
    try:
        with lock:
            payload = json.dumps(data, ensure_ascii=False)
            dirty = False
        tmp = IRIS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, IRIS_FILE)
    except OSError as e:
        log.warning("Данные Ириса не сохранены: %s", safe(e))


def mark():
    global dirty
    dirty = True


def C(chat_id):
    with lock:
        chat = data["chats"].setdefault(str(chat_id), {})
        for key, value in DEFAULTS.items():
            if key not in chat:
                chat[key] = copy.deepcopy(value)
        return chat


def day_key(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + TZ_OFFSET * 3600))


def esc(text):
    return html.escape(str(text))


def when(ts):
    return time.strftime("%d.%m.%Y", time.gmtime(ts + TZ_OFFSET * 3600))


load()


# =====================  УЧАСТНИКИ И РАНГИ  =====================

def touch(msg):
    """Запоминает участника и считает сообщения для статистики."""
    chat, now = C(msg["chat"]["id"]), time.time()
    user = msg.get("from") or {}
    chat["title"] = msg["chat"].get("title") or chat.get("title", "")
    chat.setdefault("since", int(now))

    def remember(person, count):
        if not person or person.get("is_bot") or person.get("id") == ANONYMOUS_ADMIN:
            return None
        row = chat["users"].setdefault(str(person["id"]), {"first": now, "n": 0, "d": {}})
        row["name"] = full_name(person)
        row["username"] = (person.get("username") or "").lower()
        row.pop("left", None)
        if count:
            row["n"] += 1
            row["last"] = now
            key = day_key(now)
            row["d"][key] = row["d"].get(key, 0) + 1
            if len(row["d"]) > 35:
                for old in sorted(row["d"])[:-35]:
                    row["d"].pop(old, None)
        return row

    with lock:
        remember(user, True)
        reply = msg.get("reply_to_message") or {}
        if reply.get("from") and not reply.get("sender_chat"):
            remember(reply["from"], False)
        for person in msg.get("new_chat_members") or []:
            remember(person, False)
        left = msg.get("left_chat_member")
        if left and str(left.get("id")) in chat["users"]:
            chat["users"][str(left["id"])]["left"] = True
    mark()


def display(chat_id, uid):
    row = C(chat_id)["users"].get(str(uid), {})
    return row.get("nick") or row.get("name") or f"id {uid}"


def tag(chat_id, uid):
    return mention(uid, display(chat_id, uid))


def tg_status(chat_id, uid):
    key, now = (chat_id, uid), time.time()
    hit = status_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        status = tg("getChatMember", chat_id=chat_id, user_id=uid).get("status")
    except Exception as e:
        log.warning("Ирис: getChatMember: %s", safe(e))
        status = None
    status_cache[key] = (now, status)
    return status


def stored_rank(chat_id, uid):
    return int(C(chat_id)["ranks"].get(str(uid), 0))


def rank_of(chat_id, user):
    """Ранг 0–5: владелец бота и создатель чата — 5, админы Telegram — не ниже 1."""
    uid = user.get("id")
    if is_owner(user):
        return 5
    if uid == ANONYMOUS_ADMIN:
        return 2
    rank = stored_rank(chat_id, uid)
    status = tg_status(chat_id, uid)
    if status == "creator":
        return 5
    if status == "administrator":
        rank = max(rank, 1)
    return rank


moderation.extra_rank = stored_rank  # модераторы Cloup считаются админами и для /warn, /mute и фильтров


# =====================  РАЗБОР КОМАНД  =====================

TARGET = re.compile(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})|@([A-Za-z0-9_]{4,})|(?<![\w.])(-?\d{6,})(?![\w.])")
UNIT = re.compile(r"^\s*(\d+)?\s*(сек\w*|мин\w*|мес\w*|час\w*|ч|сут\w*|дн\w*|ден\w*|нед\w*|год\w*|лет|[смдsmhdw])(?!\w)", re.I)
FOREVER = re.compile(r"^\s*(навсегда|навечно|forever)(?!\w)", re.I)


def unit_seconds(unit):
    unit = unit.lower()
    if unit in ("с", "s") or unit.startswith("сек"):
        return 1
    if unit in ("м", "m") or unit.startswith("мин"):
        return 60
    if unit.startswith("мес"):
        return 30 * 86400
    if unit in ("ч", "h") or unit.startswith("час"):
        return 3600
    if unit in ("д", "d") or unit.startswith(("сут", "дн", "ден")):
        return 86400
    if unit in ("w",) or unit.startswith("нед"):
        return 7 * 86400
    return 365 * 86400


def split_period(text, default):
    """(секунды или None = навсегда, остаток). Срок читается в начале текста: «30м», «2 часа», «1 месяц»."""
    text = text.strip()
    found = FOREVER.match(text)
    if found:
        return None, text[found.end():].strip()
    found = UNIT.match(text)
    if found and (found.group(1) or len(found.group(2)) > 2):
        number = int(found.group(1) or 1)
        return max(30, number * unit_seconds(found.group(2))), text[found.end():].strip()
    return default, text


def resolve(chat_id, username):
    for uid, row in C(chat_id)["users"].items():
        if row.get("username") == username.lower():
            return int(uid)
    return None


def find_target(c, text):
    """(id, имя, остаток текста, неизвестный ник). Цель: @ник, ссылка t.me, числовой id или ответ на сообщение."""
    found = TARGET.search(text)
    if found:
        rest = re.sub(r"[ \t]{2,}", " ", text[:found.start()] + " " + text[found.end():]).strip()
        username = found.group(1) or found.group(2)
        if username:
            uid = resolve(c.cid, username)
            return (uid, display(c.cid, uid), rest, None) if uid else (None, "", rest, "@" + username)
        uid = int(found.group(3))
        return uid, display(c.cid, uid), rest, None
    reply = c.reply
    if reply and reply.get("from") and not reply.get("sender_chat"):
        return reply["from"]["id"], display(c.cid, reply["from"]["id"]) if str(reply["from"]["id"]) in C(c.cid)["users"] \
            else full_name(reply["from"]), text, None
    return None, "", text, None


class Ctx:
    def __init__(self, msg, arg, phrase):
        self.msg, self.arg, self.phrase = msg, arg.strip(), phrase
        self.cid, self.user = msg["chat"]["id"], msg.get("from") or {}
        self.uid, self.mid = self.user.get("id"), msg.get("message_id")
        self.reply, self.c = msg.get("reply_to_message"), C(msg["chat"]["id"])
        self._rank = None

    @property
    def rank(self):
        if self._rank is None:
            self._rank = rank_of(self.cid, self.user)
        return self._rank

    def say(self, text, reply=True):
        say(self.cid, text, self.mid if reply else None)

    def target(self, required=True, me_default=False):
        uid, name, rest, missing = find_target(self, self.arg)
        self.arg = rest
        if uid is None and me_default and not missing:
            return self.uid, display(self.cid, self.uid)
        if uid is None and required:
            self.say(f"Не знаю {esc(missing)}: пусть напишет в чат или ответь на его сообщение." if missing
                     else "Укажи участника: ответом на сообщение, @ником или числовым id.")
        return uid, name


REG = []  # (фраза, ключ доступа, ранг по умолчанию, можно без префикса, функция)


def cmd(*phrases, key=None, rank=0, bare=False):
    def wrap(fn):
        for phrase in phrases:
            REG.append((phrase, key or phrases[0].lstrip("+-!~"), rank, bare, fn))
        return fn
    return wrap


def guard(c, uid):
    """Текст ошибки, если наказывать участника нельзя."""
    if uid == me.get("id"):
        return "Себя не трогаю."
    if uid == c.uid:
        return "Себя наказывать нельзя."
    if rank_of(c.cid, {"id": uid}) >= c.rank:
        return "Ранг участника не ниже твоего."
    return None


PREFIX = re.compile(r"^\s*[!./]+\s*")
NOT_MINE = object()  # обработчик отвечает так, если команда не для него (например, «да» без предложения)


def find_command(text, prefixed):
    low = text.lower().replace("ё", "е")
    for phrase, key, rank, bare, fn in REG:
        if not low.startswith(phrase):
            continue
        end = len(phrase)
        if end < len(low) and (low[end].isalnum() or low[end] == "_"):
            continue
        if prefixed or phrase[0] in "+-~" or bare == "start" or (bare and low.strip() == phrase):
            return phrase, key, rank, fn, text[end:]
    return None


def run(msg, text, prefixed):
    """True, если текст оказался командой и выполнен."""
    found = find_command(text, prefixed)
    if not found:
        return False
    phrase, key, default, fn, arg = found
    c = Ctx(msg, arg, phrase)
    need = int(c.c["dk"].get(key, default))
    if need >= 6:
        c.say(f"Команда «{esc(key)}» отключена (доступ команд).")
        return True
    if need > 0 and c.rank < need:
        c.say(f"Нужен ранг {need} ({RANK_NAMES[need]}), у тебя {c.rank}.")
        return True
    result = fn(c)
    mark()
    return result is not NOT_MINE


def process(msg):
    """True, если сообщение было командой Ириса и бот на него уже ответил."""
    if msg["chat"]["type"] not in ("group", "supergroup"):
        return False
    user = msg.get("from")
    if not user or user.get("is_bot") or msg.get("sender_chat"):
        return False
    try:
        touch(msg)
        text = msg.get("text") or ""
        if not text:
            return False
        if reputation(msg, text):
            return True
        found = PREFIX.match(text)
        return run(msg, text[found.end():] if found else text, bool(found))
    except Exception as e:
        log.error("Ирис: %s", safe(e))
        return False


# =====================  РАНГИ МОДЕРАТОРОВ  =====================

def set_rank(c, uid, new):
    old = stored_rank(c.cid, uid)
    if new:
        c.c["ranks"][str(uid)] = new
    else:
        c.c["ranks"].pop(str(uid), None)
    c.c["rank_log"].append({"t": int(time.time()), "by": c.uid, "to": uid, "old": old, "new": new})
    del c.c["rank_log"][:-100]


@cmd("+модер", "+админ", "повысить", "понизить", key="модер", rank=3)
def promote(c):
    uid, name = c.target()
    if uid is None:
        return
    old = stored_rank(c.cid, uid)
    first = c.arg.split(" ")[0] if c.arg else ""
    if first.isdigit() and len(first) < 6 and first not in ("1", "2", "3", "4", "5"):
        return c.say("Ранги бывают от 1 до 5 (0 — «!снять»).")
    if c.phrase in ("+модер", "+админ"):
        new = int(first) if first in ("1", "2", "3", "4", "5") else 1
    elif first in ("1", "2", "3", "4", "5"):
        new = int(first)
    else:
        new = old + (1 if c.phrase == "повысить" else -1)
    if not 0 <= new <= 5:
        return c.say("Ранги бывают от 0 до 5.")
    if uid == me.get("id") or c.rank < new or (old >= c.rank and c.rank < 5):
        return c.say("Нельзя: ранг назначаемого или выше твоего, или ты не можешь выдать такой ранг.")
    set_rank(c, uid, new)
    c.say(f"{'⬆️' if new >= old else '⬇️'} {mention(uid, name)}: ранг {new} ({RANK_NAMES[new]}).")


@cmd("снять", "разжаловать", key="снять модера", rank=3)
def demote(c):
    uid, name = c.target()
    if uid is None:
        return
    old = stored_rank(c.cid, uid)
    if not old:
        return c.say("У него и так нет ранга модератора.")
    if old >= c.rank and c.rank < 5:
        return c.say("Ранг участника не ниже твоего.")
    set_rank(c, uid, 0)
    c.say(f"{mention(uid, name)} больше не модератор.")


@cmd("снять всех", "разжаловать всех", key="снять всех", rank=5)
def demote_all(c):
    count = len(c.c["ranks"])
    c.c["ranks"].clear()
    c.say(f"Снял ранги у всех: {count}. Админы Telegram остаются с рангом 1.")


@cmd("снимаю полномочия", "ухожу в отставку", "разжаловать меня", key="отставка")
def resign(c):
    if not stored_rank(c.cid, c.uid):
        return c.say("У тебя нет ранга, выданного ботом.")
    set_rank(c, c.uid, 0)
    c.say("Полномочия сняты.")


@cmd("восстановить создателя", "восстановить права", "хозяин вернулся", "хв", key="создатель")
def restore_creator(c):
    if c.rank < 5:
        return c.say("Права создателя восстанавливает только создатель чата.")
    set_rank(c, c.uid, 5)
    c.say("Ранг 5 подтверждён.")


def staff_rows(c):
    rows = {int(uid): r for uid, r in c.c["ranks"].items()}
    try:
        for admin in tg("getChatAdministrators", chat_id=c.cid):
            person = admin["user"]
            if person.get("is_bot"):
                continue
            rows[person["id"]] = 5 if admin["status"] == "creator" else max(rows.get(person["id"], 0), 1)
            row = c.c["users"].setdefault(str(person["id"]), {"first": time.time(), "n": 0, "d": {}})
            row["name"] = full_name(person)
    except Exception as e:
        log.warning("Ирис: админы чата: %s", safe(e))
    return sorted(rows.items(), key=lambda item: -item[1])


@cmd("кто админ", "кто модер", "админы", "staff", "а судьи кто", key="кто админ", bare=True)
def staff(c):
    rows = staff_rows(c)
    lines = [f"{'⭐' if r >= 3 else '▫️'} {r} · {RANK_NAMES[r]}: {tag(c.cid, uid)}" for uid, r in rows[:60]]
    c.say("<b>Состав модерации</b>\n" + ("\n".join(lines) if lines else "никого"))


@cmd("созвать модеров", "позвать модеров", "позвать админов", "созвать админов", key="созвать модеров", rank=1)
def call_staff(c):
    rows = [uid for uid, r in staff_rows(c) if r][:20]
    c.say("🔔 " + " ".join(tag(c.cid, uid) for uid in rows), reply=False)


@cmd("кто назначил", "роль", key="кто назначил")
def who_assigned(c):
    uid, name = c.target(me_default=True)
    if uid is None:
        return
    for row in reversed(c.c["rank_log"]):
        if row["to"] == uid and row["new"]:
            return c.say(f"{mention(uid, name)}: ранг {row['new']} назначил(а) {tag(c.cid, row['by'])} {when(row['t'])}.")
    c.say("Нет записей о назначении.")


@cmd("модер лог", "твой модер лог", key="модер лог", rank=1)
def rank_log(c):
    rows = c.c["rank_log"][-15:]
    lines = [f"{when(r['t'])} {tag(c.cid, r['by'])} → {tag(c.cid, r['to'])}: {r['old']} → {r['new']}" for r in reversed(rows)]
    c.say("<b>Лог рангов</b>\n" + ("\n".join(lines) if lines else "пусто"))


# =====================  ВАРНЫ, МУТЫ, БАНЫ  =====================

@cmd("варн", "пред", "предупреждение", key="варн", rank=1)
def warn(c):
    uid, name = c.target()
    if uid is None:
        return
    problem = guard(c, uid)
    if problem:
        return c.say(problem)
    c.say(add_warn(c.cid, uid, name, c.arg), reply=False)


@cmd("-варн", "снять варн", key="снять варн", rank=1)
def unwarn(c):
    uid, name = c.target()
    if uid is None:
        return
    items = user_warns(c.cid, uid)
    if items:
        items.pop()
    moderation.save()
    c.say(f"Снял предупреждение с {mention(uid, name)}. Осталось: {len(items)}.")


@cmd("снять варны", "снять преды", key="снять варн", rank=1)
def unwarn_many(c):
    uid, name = c.target()
    if uid is None:
        return
    count = int(c.arg.split()[0]) if c.arg.split() and c.arg.split()[0].isdigit() else 1
    items = user_warns(c.cid, uid)
    del items[max(0, len(items) - count):]
    moderation.save()
    c.say(f"Снял предупреждений: {count}. У {mention(uid, name)} осталось: {len(items)}.")


@cmd("снять все варны", "снять все преды", key="снять варн", rank=1)
def unwarn_all(c):
    uid, name = c.target()
    if uid is None:
        return
    user_warns(c.cid, uid).clear()
    moderation.save()
    c.say(f"Все предупреждения {mention(uid, name)} сняты.")


@cmd("варны", "преды", "мои варны", "мои преды", key="варны", bare=True)
def warns(c):
    uid, name = c.target(required=False, me_default=True)
    if uid is None or c.phrase.startswith("мои"):
        uid, name = c.uid, display(c.cid, c.uid)
    if uid != c.uid and c.rank < 1:
        uid, name = c.uid, display(c.cid, c.uid)
    items = user_warns(c.cid, uid)
    limit = moderation.cfg(c.cid)["warn_limit"]
    lines = [f"{i}. {esc(w['reason'] or 'без причины')} ({when(w['time'])})" for i, w in enumerate(items, 1)]
    c.say(f"{mention(uid, name)}: предупреждений {len(items)}/{limit}" + ("\n" + "\n".join(lines) if lines else ""))


@cmd("варнлист", key="варнлист", rank=1)
def warn_list(c):
    rows = [(uid, w) for uid, w in moderation.data["warns"].get(str(c.cid), {}).items() if w]
    lines = [f"{tag(c.cid, uid)} — {len(w)}: {esc(w[-1]['reason'] or 'без причины')}" for uid, w in rows[:40]]
    c.say("<b>Предупреждения чата</b>\n" + ("\n".join(lines) if lines else "ни у кого нет"))


@cmd("варны лимит", key="варны лимит", rank=3)
def warn_limit(c):
    if not c.arg.isdigit() or not 1 <= int(c.arg) <= 20:
        return c.say("Напиши число от 1 до 20: «!варны лимит 3».")
    moderation.set_cfg(c.cid, warn_limit=int(c.arg))
    c.say(f"Наказание после {c.arg} предупреждений.")


@cmd("варны чс", key="варны лимит", rank=3)
def warn_action(c):
    word = c.arg.lower()
    if word not in ("бан", "мут"):
        return c.say("Напиши «!варны чс бан» или «!варны чс мут».")
    moderation.set_cfg(c.cid, warn_action="ban" if word == "бан" else "mute")
    c.say("Готово: наказание за лимит варнов — " + ("бан." if word == "бан" else "мут на сутки."))


@cmd("мут", "заткнуть", "mute", key="мут", rank=1)
def mute(c):
    uid, name = c.target()
    if uid is None:
        return
    problem = guard(c, uid)
    if problem:
        return c.say(problem)
    seconds, reason = split_period(c.arg, 3600)
    try:
        restrict(c.cid, uid, seconds)
    except Exception as e:
        return c.say(explain(e))
    c.c["mutes"][str(uid)] = {"until": int(time.time() + seconds) if seconds else None, "reason": reason[:200],
                              "by": c.uid, "name": name}
    c.say(f"🔇 {mention(uid, name)} в муте {human(seconds)}." + (f"\nПричина: {esc(reason)}" if reason else ""), reply=False)


@cmd("-мут", "размут", "unmute", "снять мут", "говори", key="снять мут", rank=1)
def unmute(c):
    uid, name = c.target()
    if uid is None:
        return
    try:
        unrestrict(c.cid, uid)
    except Exception as e:
        return c.say(explain(e))
    c.c["mutes"].pop(str(uid), None)
    c.say(f"🔊 {mention(uid, name)} снова может писать.", reply=False)


@cmd("муты", key="муты", rank=1)
def mutes(c):
    now = time.time()
    rows = [(uid, m) for uid, m in c.c["mutes"].items() if not m["until"] or m["until"] > now]
    lines = [f"{tag(c.cid, int(uid))} — " + ("навсегда" if not m["until"] else f"ещё {int((m['until'] - now) // 60)} мин")
             + (f": {esc(m['reason'])}" if m["reason"] else "") for uid, m in rows[:40]]
    c.say("<b>Муты (по записям бота)</b>\n" + ("\n".join(lines) if lines else "нет"))


@cmd("проверить мут", key="муты", rank=1)
def check_mute(c):
    uid, name = c.target()
    if uid is None:
        return
    m, now = c.c["mutes"].get(str(uid)), time.time()
    active = m and (not m["until"] or m["until"] > now)
    c.say(f"{mention(uid, name)}: " + ("в муте." if active else "мута нет."))


@cmd("бан", "чс", "ban", "permban", key="бан", rank=2)
def ban(c):
    uid, name = c.target()
    if uid is None:
        return
    problem = guard(c, uid)
    if problem:
        return c.say(problem)
    seconds, reason = split_period(c.arg, None)
    try:
        params = {"until_date": int(time.time() + seconds)} if seconds else {}
        tg("banChatMember", chat_id=c.cid, user_id=uid, **params)
    except Exception as e:
        return c.say(explain(e))
    c.c["bans"][str(uid)] = {"reason": reason[:200], "by": c.uid, "time": int(time.time()), "name": name,
                             "until": int(time.time() + seconds) if seconds else None}
    c.say(f"🔨 {mention(uid, name)} забанен {human(seconds)}." + (f"\nПричина: {esc(reason)}" if reason else ""), reply=False)


@cmd("разбан", "вернуть", "unban", key="разбан", rank=2)
def unban(c):
    uid, name = c.target()
    if uid is None:
        return
    try:
        tg("unbanChatMember", chat_id=c.cid, user_id=uid, only_if_banned=True)
    except Exception as e:
        return c.say(explain(e))
    c.c["bans"].pop(str(uid), None)
    c.say(f"✅ {mention(uid, name)} разбанен: может вернуться по ссылке.", reply=False)


@cmd("кик", "kick", key="кик", rank=2)
def kick(c):
    uid, name = c.target()
    if uid is None:
        return
    problem = guard(c, uid)
    if problem:
        return c.say(problem)
    try:
        tg("banChatMember", chat_id=c.cid, user_id=uid)
        tg("unbanChatMember", chat_id=c.cid, user_id=uid, only_if_banned=True)
    except Exception as e:
        return c.say(explain(e))
    if c.arg.lower().startswith("тихо"):
        return delete(c.cid, c.mid)
    c.say(f"👢 {mention(uid, name)} выгнан (может вернуться по ссылке).", reply=False)


@cmd("кик тихо", key="кик", rank=2)
def kick_quiet(c):
    c.arg = "тихо " + c.arg
    return kick(c)


@cmd("банлист", key="банлист", rank=1)
def ban_list(c):
    lines = [f"{tag(c.cid, int(uid))} — " + ("навсегда" if not b["until"] else "до " + when(b["until"]))
             + (f": {esc(b['reason'])}" if b["reason"] else "") for uid, b in list(c.c["bans"].items())[-40:]]
    c.say("<b>Баны (по записям бота)</b>\n" + ("\n".join(lines) if lines else "пусто"))


@cmd("причина", key="причина", rank=1)
def reason(c):
    uid, name = c.target()
    if uid is None:
        return
    b = c.c["bans"].get(str(uid))
    if not b:
        return c.say("Записи о бане нет.")
    c.say(f"{mention(uid, name)}: {esc(b['reason'] or 'причина не указана')}. Забанил {tag(c.cid, b['by'])}, {when(b['time'])}.")


@cmd("амнистия", key="амнистия", rank=4)
def amnesty(c):
    done = 0
    for uid in list(c.c["bans"]):
        try:
            tg("unbanChatMember", chat_id=c.cid, user_id=int(uid), only_if_banned=True)
            done += 1
        except Exception as e:
            log.warning("Ирис: амнистия: %s", safe(e))
        c.c["bans"].pop(uid, None)
    c.say(f"Амнистия: разбанено {done}.")


# =====================  НАСТРОЙКА ЧАТА  =====================

@cmd("закреп", "пин", "pin", key="закреп", rank=1)
def pin(c):
    mid = c.reply["message_id"] if c.reply else (int(c.arg) if c.arg.isdigit() else None)
    if not mid:
        return c.say("Ответь на сообщение или укажи его id: «!закреп 123». Узнать id: «!смс ид».")
    try:
        tg("pinChatMessage", chat_id=c.cid, message_id=mid)
    except Exception as e:
        c.say(explain(e))


@cmd("открепить", "анпин", "unpin", key="закреп", rank=1)
def unpin(c):
    mid = c.reply["message_id"] if c.reply else (int(c.arg) if c.arg.isdigit() else None)
    try:
        tg("unpinChatMessage", chat_id=c.cid, **({"message_id": mid} if mid else {}))
        c.say("Откреплено.")
    except Exception as e:
        c.say(explain(e))


@cmd("название", key="название чата", rank=3)
def title(c):
    if not c.arg:
        return c.say("Напиши: «!название новое имя чата».")
    try:
        tg("setChatTitle", chat_id=c.cid, title=c.arg[:128])
    except Exception as e:
        c.say(explain(e))


@cmd("+описание чата", key="название чата", rank=3)
def set_about_chat(c):
    try:
        tg("setChatDescription", chat_id=c.cid, description=c.arg[:255])
        c.say("Описание чата обновлено.")
    except Exception as e:
        c.say(explain(e))


@cmd("-описание чата", key="название чата", rank=3)
def clear_about_chat(c):
    try:
        tg("setChatDescription", chat_id=c.cid, description="")
        c.say("Описание удалено.")
    except Exception as e:
        c.say(explain(e))


@cmd("-чат", key="закрыть чат", rank=2)
def close_chat(c):
    try:
        perms = tg("getChat", chat_id=c.cid).get("permissions") or {}
        if perms.get("can_send_messages") is not False:
            c.c["saved_perms"] = perms
        closed = dict(perms, can_send_messages=False)
        tg("setChatPermissions", chat_id=c.cid, permissions=closed)
        c.say("🔒 Чат закрыт: пишут только админы. Открыть: «+чат».")
    except Exception as e:
        c.say(explain(e))


@cmd("+чат", key="закрыть чат", rank=2)
def open_chat(c):
    try:
        perms = c.c.get("saved_perms") or moderation.mute_rights(True)
        tg("setChatPermissions", chat_id=c.cid, permissions=dict(perms, can_send_messages=True))
        c.say("🔓 Чат открыт.")
    except Exception as e:
        c.say(explain(e))


@cmd("+чат ссылка", "+чат-ссылка", key="чат ссылка", rank=2)
def make_link(c):
    try:
        c.c["link"] = tg("exportChatInviteLink", chat_id=c.cid)
        c.say(f"Ссылка на чат: {c.c['link']}")
    except Exception as e:
        c.say(explain(e))


@cmd("-чат ссылка", "-чат-ссылка", key="чат ссылка", rank=2)
def drop_link(c):
    c.c["link"] = ""
    c.say("Ссылка забыта. Отозвать её в Telegram можно в настройках чата.")


@cmd("чат ссылка", "чат-ссылка", key="чат ссылка")
def show_link(c):
    c.say(c.c["link"] or "Ссылки нет: админ может создать её командой «+чат ссылка».")


@cmd("чат ид", "код чата", "код беседы", key="чат ид")
def chat_id_info(c):
    c.say(f"ID чата: <code>{c.cid}</code>")


@cmd("смс ид", key="смс ид")
def message_id(c):
    c.say(f"ID сообщения: <code>{c.reply['message_id'] if c.reply else c.mid}</code>" + ("" if c.reply else " (ответь на нужное)"))


@cmd("+правила", key="правила", rank=3)
def set_rules(c):
    if not c.arg:
        return c.say("Напиши: «+правила» и текст со следующей строки.")
    moderation.set_cfg(c.cid, rules=c.arg[:3000])
    c.say("Правила сохранены. Посмотреть: «!правила».")


@cmd("правила", key="правила")
def show_rules(c):
    text = moderation.cfg(c.cid)["rules"] or moderation.DEFAULT_RULES
    c.say("<b>📜 Правила чата</b>\n" + esc(text))


@cmd("+приветствие", key="приветствие", rank=3)
def set_welcome(c):
    if not c.arg:
        return c.say("Напиши: «+приветствие» и текст со следующей строки. Можно {имя}, {chat}, {rules}.")
    moderation.set_cfg(c.cid, welcome_text=c.arg.replace("{имя}", "{name}")[:1000], welcome=True)
    c.say("Приветствие сохранено и включено.")


@cmd("+ссылки", key="ссылки", rank=2)
def allow_links(c):
    moderation.set_cfg(c.cid, links=False)
    c.say("Ссылки разрешены.")


@cmd("-ссылки", key="ссылки", rank=2)
def forbid_links(c):
    moderation.set_cfg(c.cid, links=True)
    c.say("Ссылки запрещены: сообщение удаляется и выдаётся предупреждение.")


@cmd("репорт", "report", key="репорт", bare=False)
def report(c):
    moderation.run_command(c.msg, "/report", c.arg)


# =====================  ЧИСТКА ЧАТА  =====================

def delete_many(chat_id, ids):
    done = 0
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            tg("deleteMessages", chat_id=chat_id, message_ids=chunk)
            done += len(chunk)
        except Exception as e:
            log.warning("Ирис: чистка: %s", safe(e))
    return done


@cmd("-смс", key="смс", rank=1)
def purge_up(c):
    words = c.arg.lower().split()
    quiet = "тихо" in words
    number = next((int(w) for w in words if w.isdigit()), None)
    if c.reply and number is None:
        delete(c.cid, c.reply["message_id"])
        return delete(c.cid, c.mid)
    if not number:
        return c.say("Ответь на сообщение («-смс») или напиши число: «-смс 20».")
    if time.time() - purge_time.get(c.cid, 0) < 20:
        return c.say("Подожди немного: чистка не чаще раза в 20 секунд.")
    purge_time[c.cid] = time.time()
    number = min(number, 100)
    delete_many(c.cid, list(range(max(1, c.mid - number), c.mid + 1)))
    if not quiet:
        c.say(f"🧹 Убрал до {number} сообщений выше (старше 48 часов Telegram не даёт удалять).", reply=False)


@cmd("пург", "purge", key="смс", rank=2)
def purge_down(c):
    if not c.reply:
        return c.say("Ответь командой на сообщение, ниже которого нужно всё удалить.")
    words = c.arg.lower().split()
    number = next((int(w) for w in words if w.isdigit()), None)
    start = c.reply["message_id"] + 1
    end = min(c.mid, start + number - 1) if number else c.mid
    if time.time() - purge_time.get(c.cid, 0) < 20:
        return c.say("Подожди немного: чистка не чаще раза в 20 секунд.")
    purge_time[c.cid] = time.time()
    delete_many(c.cid, list(range(start, min(end, start + 999) + 1)))
    if "тихо" not in words:
        c.say("🧹 Готово (до 1000 сообщений, не старше 48 часов).", reply=False)


def silent_members(c, seconds, never_wrote=False):
    """Участники, которых давно не видно (или вообще не писали). Админов и модераторов не трогаем."""
    now, rows = time.time(), []
    protected = {uid for uid, _ in staff_rows(c)} | {c.uid, me.get("id")}
    for uid, row in c.c["users"].items():
        if row.get("left") or int(uid) in protected:
            continue
        if never_wrote and (row["n"] or now - row["first"] < seconds):
            continue
        if not never_wrote and now - row.get("last", row["first"]) < seconds:
            continue
        rows.append(int(uid))
    return rows


def kick_many(c, uids):
    done = 0
    for uid in uids[:200]:
        try:
            tg("banChatMember", chat_id=c.cid, user_id=uid)
            tg("unbanChatMember", chat_id=c.cid, user_id=uid, only_if_banned=True)
            c.c["users"][str(uid)]["left"] = True
            done += 1
        except Exception as e:
            log.warning("Ирис: кик: %s", safe(e))
        time.sleep(0.15)
    return done


def inactive_command(c, never_wrote, kick_it):
    confirmed = bool(re.search(r"подтверждаю", c.arg, re.I))
    seconds, _ = split_period(re.sub(r"подтверждаю", "", c.arg, flags=re.I), 30 * 86400 if not never_wrote else 7 * 86400)
    seconds = seconds or 86400
    if kick_it and seconds < 86400:
        return c.say("Минимальный срок для кика: 24 часа.")
    rows = silent_members(c, seconds, never_wrote)
    if not kick_it:
        lines = [f"{tag(c.cid, uid)}" for uid in rows[:40]]
        return c.say(f"<b>{'Молчуны' if never_wrote else 'Неактив'}: {len(rows)}</b> (только те, кого бот видел)\n" + "\n".join(lines))
    if not rows:
        return c.say("Некого исключать (бот знает только тех, кого видел в чате).")
    if not confirmed:
        return c.say(f"Будет исключено участников: {len(rows)} (максимум 200 за раз). Если уверен, повтори команду со словом «подтверждаю».")
    c.say(f"Исключил участников: {kick_many(c, rows)}.", reply=False)


cmd("список неактив", "кто неактив", key="неактив", rank=1)(lambda c: inactive_command(c, False, False))
cmd("кик неактив", key="кик неактив", rank=3)(lambda c: inactive_command(c, False, True))
cmd("список молчунов", "кто молчун", key="молчуны", rank=1)(lambda c: inactive_command(c, True, False))
cmd("кик молчунов", key="кик молчунов", rank=3)(lambda c: inactive_command(c, True, True))


# =====================  АНКЕТА  =====================

def row_of(c, uid):
    return c.c["users"].setdefault(str(uid), {"first": time.time(), "n": 0, "d": {}})


def text_field(field, label, limit, view_phrase=None):
    """Команды «+звание текст» / «звание» / «-звание»."""
    def setter(c):
        text = c.arg.strip()
        if not text:
            return c.say(f"Напиши: «+{label} текст». Не длиннее {limit} символов.")
        row_of(c, c.uid)[field] = text[:limit]
        c.say(f"Готово: {label} — {esc(text[:limit])}.")

    def remover(c):
        row_of(c, c.uid).pop(field, None)
        c.say(f"{label.capitalize()}: удалено.")

    def viewer(c):
        uid, name = c.target(required=False, me_default=True)
        value = C(c.cid)["users"].get(str(uid), {}).get(field)
        c.say(f"{mention(uid, name)}: {esc(value)}" if value else f"{label.capitalize()} не задано.")
    return setter, remover, viewer


for _field, _label, _limit in (("nick", "ник", 30), ("title", "звание", 30), ("motto", "девиз", 100)):
    _set, _del, _view = text_field(_field, _label, _limit)
    cmd("+" + _label, key="установить " + _label)(_set)
    cmd("-" + _label, _label + " удалить", key="установить " + _label)(_del)
    cmd(_label, key="показать " + _label)(
        lambda c, _s=_set, _v=_view: _s(c) if c.arg and not TARGET.search(c.arg) and not c.reply and c.phrase in ("ник", "звание") else _v(c))


@cmd("о себе", "+о себе", key="описание", bare="start")
def about_set(c):
    if not c.arg:
        return c.say("Напиши «о себе» и текст (можно со следующей строки).")
    row_of(c, c.uid)["about"] = c.arg[:3800]
    c.say("Описание сохранено.")


@cmd("-о себе", key="описание")
def about_del(c):
    row_of(c, c.uid).pop("about", None)
    c.say("Описание удалено.")


@cmd("описание", key="описание")
def about_view(c):
    uid, name = c.target(me_default=True)
    value = C(c.cid)["users"].get(str(uid), {}).get("about")
    c.say(f"<b>{esc(name)}</b>\n{esc(value)}" if value else "Описание не задано.")


@cmd("мой пол", key="анкета", bare="start")
def gender_set(c):
    word = c.arg.lower()
    if word not in ("м", "ж", "др"):
        return c.say("Напиши: «мой пол м», «мой пол ж» или «мой пол др».")
    row_of(c, c.uid)["gender"] = word
    c.say("Пол записан.")


@cmd("мой город", key="анкета", bare="start")
def city_set(c):
    if not c.arg:
        return c.say("Напиши: «мой город Москва».")
    row_of(c, c.uid)["city"] = c.arg[:40]
    c.say("Город записан.")


@cmd("мой др", key="анкета", bare="start")
def bday_set(c):
    found = re.match(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", c.arg)
    if not found:
        return c.say("Напиши: «мой др 05.12.2001» (год можно не указывать).")
    row_of(c, c.uid)["bday"] = found.group(0)
    c.say("День рождения записан. Напоминания о нём работают отдельно: «мой день рождения 05.12».")


@cmd("-мой пол", "-мой город", "-мой др", key="анкета")
def profile_clear(c):
    field = {"-мой пол": "gender", "-мой город": "city", "-мой др": "bday"}[c.phrase]
    row_of(c, c.uid).pop(field, None)
    c.say("Удалено из анкеты.")


def counts(row, days):
    cutoff = day_key(time.time() - (days - 1) * 86400)
    return sum(v for d, v in row.get("d", {}).items() if d >= cutoff)


@cmd("кто я", "хто я", "профиль", "кто ты", "анкета", "моя анкета", key="профиль", bare=True)
def profile(c):
    uid, name = c.target(required=False, me_default=True)
    if uid is None or c.phrase in ("кто я", "хто я", "моя анкета"):
        uid, name = c.uid, display(c.cid, c.uid)
    row = c.c["users"].get(str(uid), {})
    rank = rank_of(c.cid, {"id": uid})
    warns_now, limit = len(user_warns(c.cid, uid)), moderation.cfg(c.cid)["warn_limit"]
    lines = [f"👤 <b>{esc(row.get('name') or name)}</b>" + (f" «{esc(row['nick'])}»" if row.get("nick") else "")]
    if row.get("title") or row.get("motto"):
        lines.append(" · ".join(x for x in (f"🎖 {esc(row.get('title'))}" if row.get("title") else "",
                                            f"💬 {esc(row.get('motto'))}" if row.get("motto") else "") if x))
    lines.append(f"Ранг: {rank} ({RANK_NAMES[rank]})")
    lines.append(f"Сообщений: {row.get('n', 0)} (за неделю {counts(row, 7)})" +
                 (f" · в чате с {when(row['first'])}" if row.get("first") else ""))
    lines.append(f"⭐ Репутация: {c.c['rep'].get(str(uid), 0)} · ⚠️ Варны: {warns_now}/{limit}")
    extras = []
    if c.c["awards"].get(str(uid)):
        extras.append(f"🏅 наград {len(c.c['awards'][str(uid)])}")
    for kind, word in (("clans", "клан"), ("clubs", "кружков")):
        mine = [g for g in c.c[kind].values() if uid in g["members"]]
        if mine:
            extras.append(f"{word}: " + ", ".join(esc(g["name"]) for g in mine[:3]))
    wed = marriage_of(c, uid)
    if wed:
        extras.append("💍 в браке с " + tag(c.cid, wed["b"] if wed["a"] == uid else wed["a"]))
    if extras:
        lines.append(" · ".join(extras))
    bio = [x for x in (row.get("city") and "г. " + row["city"], row.get("gender") and "пол: " + row["gender"],
                       row.get("bday") and "ДР: " + row["bday"]) if x]
    if bio:
        lines.append(esc(" · ".join(bio)))
    if row.get("about"):
        lines.append("\n" + esc(row["about"][:600]))
    c.say("\n".join(lines))


@cmd("ид", key="ид")
def id_info(c):
    uid, name = c.target(me_default=True)
    if uid is not None:
        c.say(f"{mention(uid, name)}: <code>{uid}</code>")


@cmd("регистрация", "рег", key="регистрация")
def seen_since(c):
    uid, name = c.target(me_default=True)
    row = C(c.cid)["users"].get(str(uid))
    c.say(f"{mention(uid, name)}: бот увидел в этом чате {when(row['first'])}." if row else "Этого участника бот ещё не видел.")


# =====================  СТАТИСТИКА  =====================

def present(c):
    return {uid: row for uid, row in c.c["users"].items() if not row.get("left")}


def board(c, title, rows):
    lines = [f"{i}. {tag(c.cid, int(uid))} — {value}" for i, (uid, value) in enumerate(rows, 1)]
    c.say(f"<b>{title}</b>\n" + ("\n".join(lines) if lines else "пока пусто"))


@cmd("топ", "стата", "топ чата", key="стата")
def top(c):
    words = c.arg.lower().split()
    limit = next((min(int(w), 100) for w in words if w.isdigit()), 10)
    days, label = 1, "сегодня"
    for word in words:
        if word.startswith(("нед",)):
            days, label = 7, "за неделю"
        elif word.startswith("мес"):
            days, label = 30, "за месяц"
        elif word.startswith(("вс", "все")):
            days, label = None, "за всё время"
    rows = [(uid, row["n"] if days is None else counts(row, days)) for uid, row in present(c).items()]
    board(c, f"Топ сообщений {label}", sorted([r for r in rows if r[1]], key=lambda r: -r[1])[:limit])


@cmd("моя стата", key="стата", bare=False)
def my_stats(c):
    row = row_of(c, c.uid)
    ranked = sorted(present(c).items(), key=lambda item: -item[1]["n"])
    place = next((i for i, (uid, _) in enumerate(ranked, 1) if uid == str(c.uid)), "—")
    c.say(f"{tag(c.cid, c.uid)}: сегодня {counts(row, 1)}, неделя {counts(row, 7)}, месяц {counts(row, 30)}, "
          f"всего {row['n']}. Место в чате: {place} из {len(ranked)}.")


@cmd("олды", key="олды")
def olds(c):
    rows = sorted(present(c).items(), key=lambda item: item[1]["first"])[:15]
    board(c, "Старожилы (по записям бота)", [(uid, when(row["first"])) for uid, row in rows])


@cmd("новички", key="новички")
def newcomers(c):
    rows = sorted(present(c).items(), key=lambda item: -item[1]["first"])[:15]
    board(c, "Новички", [(uid, when(row["first"])) for uid, row in rows])


@cmd("чат инфо", "население", key="чат инфо", bare=True)
def chat_info_cmd(c):
    try:
        members = tg("getChatMemberCount", chat_id=c.cid)
    except Exception:
        members = "?"
    known = present(c)
    total = sum(row["n"] for row in known.values())
    week = sum(counts(row, 7) for row in known.values())
    c.say(f"<b>{esc(c.msg['chat'].get('title', 'Чат'))}</b>\nУчастников: {members} (бот знает {len(known)})\n"
          f"Сообщений за всё время: {total}, за неделю: {week}\nМодераторов: {len([1 for _ in staff_rows(c)])}")


def mention_chunks(c, uids, head):
    for i in range(0, len(uids), 20):
        say(c.cid, (esc(head) + "\n" if head and i == 0 else "") + " ".join(tag(c.cid, uid) for uid in uids[i:i + 20]))


@cmd("созвать всех", "общий сбор", key="общий сбор", rank=1)
def call_all(c):
    mention_chunks(c, [int(uid) for uid in present(c)][:200], c.arg)


@cmd("позвать", key="позвать", rank=0)
def call_some(c):
    found = {int(m.group(3)) for m in TARGET.finditer(c.arg) if m.group(3)}
    for m in TARGET.finditer(c.arg):
        uid = resolve(c.cid, m.group(1) or m.group(2)) if (m.group(1) or m.group(2)) else None
        if uid:
            found.add(uid)
    if c.reply and c.reply.get("from"):
        found.add(c.reply["from"]["id"])
    if not found:
        return c.say("Укажи, кого позвать: «!позвать @ник @ник».")
    mention_chunks(c, list(found)[:20], "")


# =====================  РЕПУТАЦИЯ И НАГРАДЫ  =====================

REP_WORDS = ("лайк", "респект", "уважение", "жиза", "красавчик", "справедливо", "плюс")
REP = re.compile(r"^\s*(?:(\++|-+)|([+-])(\d{1,3})|(" + "|".join(REP_WORDS) + r"))\s*$", re.I)


def reputation(msg, text):
    """«+», «++», «+5», «-» ответом на сообщение меняют репутацию автора."""
    found = REP.match(text)
    reply = msg.get("reply_to_message")
    if not found or not reply or not reply.get("from") or reply.get("sender_chat") or reply["from"].get("is_bot"):
        return False
    cid, giver, target = msg["chat"]["id"], msg["from"], reply["from"]
    if giver["id"] == target["id"]:
        return False
    sign = 1
    if found.group(1):
        amount, sign = len(found.group(1)), (1 if found.group(1)[0] == "+" else -1)
    elif found.group(2):
        amount, sign = int(found.group(3)), (1 if found.group(2) == "+" else -1)
    else:
        amount = 1
    chat = C(cid)
    rank = rank_of(cid, giver)
    if sign < 0 and rank < 1:
        return False  # минусы только модераторам
    if time.time() - last_plus.get((cid, giver["id"]), 0) < 20:
        return False
    last_plus[(cid, giver["id"])] = time.time()
    amount = max(1, min(amount, 1 + 2 * rank))
    total = chat["rep"].get(str(target["id"]), 0) + sign * amount
    chat["rep"][str(target["id"])] = total
    mark()
    say(cid, f"{'👍' if sign > 0 else '👎'} {tag(cid, giver['id'])} → {tag(cid, target['id'])}: {sign * amount:+d}, "
             f"репутация {total}", msg.get("message_id"))
    return True


@cmd("рейтинг", key="рейтинг")
def rating(c):
    rows = sorted(((uid, v) for uid, v in c.c["rep"].items() if v), key=lambda r: -r[1])[:15]
    board(c, "Рейтинг репутации", rows)


@cmd("сбросить рейтинг", "обнулить рейтинг", key="сброс рейтинга", rank=3)
def rating_reset(c):
    c.c["rep"].clear()
    c.say("Рейтинг обнулён.")


@cmd("наградить", key="наградить", rank=1)
def award(c):
    uid, name = c.target()
    if uid is None:
        return
    first, _, rest = c.arg.partition("\n")
    degree = 1
    found = re.match(r"^([1-8])(?!\d)\s*(.*)", first.strip())
    if found:
        degree, first = int(found.group(1)), found.group(2)
    text = (first + "\n" + rest).strip()
    if not text:
        return c.say("Опиши заслугу: «!наградить 3 @ник» и на следующей строке описание.")
    if degree > (c.rank if c.rank < 5 else 8):
        return c.say(f"С твоим рангом можно награждать до {c.rank} степени.")
    c.c["awards"].setdefault(str(uid), []).append({"deg": degree, "text": text[:300], "by": c.uid, "time": int(time.time())})
    c.say(f"🏅 {mention(uid, name)} награждён(а) медалью {degree} степени:\n{esc(text[:300])}", reply=False)


@cmd("награды", "мои награды", key="награды", bare=True)
def awards(c):
    uid, name = c.target(required=False, me_default=True)
    if uid is None or c.phrase == "мои награды":
        uid, name = c.uid, display(c.cid, c.uid)
    items = c.c["awards"].get(str(uid), [])
    lines = [f"{i}. {'🥇' if a['deg'] >= 5 else '🏅'} {a['deg']} ст.: {esc(a['text'])} — {tag(c.cid, a['by'])}"
             for i, a in enumerate(items, 1)]
    c.say(f"<b>Награды {esc(name)}</b>\n" + ("\n".join(lines) if lines else "пока нет"))


@cmd("снять награду", "-награда", key="снятие наград", rank=2)
def award_remove(c):
    uid, name = c.target()
    if uid is None:
        return
    items = c.c["awards"].get(str(uid), [])
    if not c.arg.strip().isdigit() or not 1 <= int(c.arg) <= len(items):
        return c.say("Укажи номер награды: «!снять награду 2 @ник».")
    items.pop(int(c.arg) - 1)
    c.say("Награда снята.")


@cmd("снять все награды", key="снятие наград", rank=2)
def award_clear(c):
    uid, name = c.target()
    if uid is None:
        return
    c.c["awards"].pop(str(uid), None)
    c.say(f"Все награды {mention(uid, name)} сняты.")


# =====================  ЗАКЛАДКИ И ЗАМЕТКИ  =====================

def message_link(chat, mid):
    if chat.get("username"):
        return f"https://t.me/{chat['username']}/{mid}"
    cid = str(chat["id"])
    return f"https://t.me/c/{cid[4:]}/{mid}" if cid.startswith("-100") else ""


def next_id(c, kind):
    c.c["seqs"][kind] = c.c["seqs"].get(kind, 0) + 1
    return c.c["seqs"][kind]


@cmd("+закладка", key="добавить закладку")
def mark_add(c):
    first, _, rest = c.arg.partition("\n")
    if not first.strip():
        return c.say("Напиши: «+закладка название» и текст со следующей строки или ответом на сообщение.")
    target_mid = c.reply["message_id"] if c.reply else c.mid
    text = rest.strip() or ((c.reply or {}).get("text") or (c.reply or {}).get("caption") or "")
    item = {"id": next_id(c, "marks"), "title": first.strip()[:60], "text": text[:3000], "by": c.uid, "time": int(time.time()),
            "link": message_link(c.msg["chat"], target_mid)}
    c.c["marks"].append(item)
    c.say(f"🔖 Закладка №{item['id']} «{esc(item['title'])}» добавлена. Смотреть: «!чатбук».")


def mark_line(c, m):
    title_text = f'<a href="{m["link"]}">{esc(m["title"])}</a>' if m["link"] else esc(m["title"])
    return f"{m['id']}. {title_text} — {tag(c.cid, m['by'])}"


@cmd("чатбук", key="чатбук", bare=True)
def chat_book(c):
    c.say("<b>📚 Чатбук</b>\n" + ("\n".join(mark_line(c, m) for m in c.c["marks"][-40:]) or "закладок нет"))


@cmd("мои закладки", "закладки", key="чатбук")
def my_marks(c):
    uid, name = c.target(required=False, me_default=True)
    mine = [m for m in c.c["marks"] if m["by"] == (c.uid if c.phrase == "мои закладки" else uid)]
    c.say("<b>Закладки</b>\n" + ("\n".join(mark_line(c, m) for m in mine[-40:]) or "пусто"))


@cmd("закладка", key="вызвать закладку")
def mark_show(c):
    item = next((m for m in c.c["marks"] if str(m["id"]) == c.arg.strip()), None)
    if not item:
        return c.say("Нет такой закладки. Список: «!чатбук».")
    c.say(f"🔖 {mark_line(c, item)}\n{esc(item['text'])}")


@cmd("-закладка", "удалить закладку", key="удаление закладок")
def mark_del(c):
    item = next((m for m in c.c["marks"] if str(m["id"]) == c.arg.strip()), None)
    if not item:
        return c.say("Нет такой закладки.")
    if item["by"] != c.uid and c.rank < 1:
        return c.say("Чужую закладку удалить может только модератор.")
    c.c["marks"].remove(item)
    c.say("Закладка удалена.")


def find_note(c, key):
    key = key.strip().lower()
    for name, note in c.c["notes"].items():
        if key == name.lower() or key == str(note["id"]):
            return name, note
    return None, None


@cmd("+заметка", key="управление заметками", rank=1)
def note_add(c):
    first, _, rest = c.arg.partition("\n")
    name = first.strip()[:40]
    text = rest.strip() or ((c.reply or {}).get("text") or "")
    if not name or not text:
        return c.say("Напиши: «+заметка название» и текст со следующей строки.")
    if len(c.c["notes"]) >= 100 and name not in c.c["notes"]:
        return c.say("Заметок уже 100: удали ненужные.")
    c.c["notes"][name] = {"id": next_id(c, "notes"), "text": text[:4000], "by": c.uid, "time": int(time.time())}
    c.say(f"📝 Заметка «{esc(name)}» сохранена. Открыть: «!заметка {esc(name)}».")


@cmd("~заметка", key="управление заметками", rank=1)
def note_edit(c):
    first, _, rest = c.arg.partition("\n")
    name, note = find_note(c, first)
    if not note or not rest.strip():
        return c.say("Напиши: «~заметка название» и новый текст со следующей строки.")
    note["text"] = rest.strip()[:4000]
    c.say("Заметка обновлена.")


@cmd("-заметка", key="управление заметками", rank=1)
def note_del(c):
    name, note = find_note(c, c.arg)
    if not note:
        return c.say("Нет такой заметки.")
    c.c["notes"].pop(name)
    c.say("Заметка удалена.")


@cmd("заметки", key="вызов списка заметок")
def note_list(c):
    lines = [f"{n['id']}. {esc(name)}" for name, n in c.c["notes"].items()]
    c.say("<b>📝 Заметки</b>\n" + ("\n".join(lines[:60]) or "пока нет"))


@cmd("заметка", key="вызвать заметку")
def note_show(c):
    name, note = find_note(c, c.arg)
    if not note:
        return c.say("Нет такой заметки. Список: «!заметки».")
    c.say(f"<b>{esc(name)}</b>\n{esc(note['text'])}")


# =====================  ТАЙМЕРЫ  =====================

def add_timer(c, at, command):
    if len(c.c["timers"]) >= 5:
        return c.say("Таймеров уже 5: удали лишний («-таймер 1»).")
    if not command:
        return c.say("Со следующей строки напиши, что сделать: текст или команду.")
    item = {"id": next_id(c, "timers"), "at": int(at), "text": command[:1000], "user": {"id": c.uid, "first_name": c.user.get("first_name", ""),
                                                                           "username": c.user.get("username", "")}}
    c.c["timers"].append(item)
    c.say(f"⏰ Таймер №{item['id']} сработает {time.strftime('%d.%m.%Y %H:%M', time.gmtime(at + TZ_OFFSET * 3600))}.")


@cmd("таймер через", key="таймер", rank=1)
def timer_after(c):
    first, _, command = c.arg.partition("\n")
    seconds, extra = split_period(first, 0)
    if not seconds or seconds > 365 * 86400:
        return c.say("Напиши: «таймер через 30 минут» и команду со следующей строки (до 1 года).")
    add_timer(c, time.time() + seconds, (extra + "\n" + command).strip())


@cmd("таймер на", key="таймер", rank=1)
def timer_at(c):
    first, _, command = c.arg.partition("\n")
    found = re.match(r"^\s*(?:(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?)?\s*(?:(\d{1,2}):(\d{2}))?\s*(.*)$", first)
    if not found or not (found.group(1) or found.group(4)):
        return c.say("Напиши: «таймер на 25.12.26 18:30» и команду со следующей строки.")
    now = time.gmtime(time.time() + TZ_OFFSET * 3600)
    day, month = int(found.group(1) or now.tm_mday), int(found.group(2) or now.tm_mon)
    year = int(found.group(3) or now.tm_year)
    year += 2000 if year < 100 else 0
    hour, minute = int(found.group(4) or 0), int(found.group(5) or 0)
    try:
        at = calendar.timegm((year, month, day, hour, minute, 0)) - TZ_OFFSET * 3600
    except (ValueError, OverflowError):
        return c.say("Не понял дату.")
    if at < time.time() and not found.group(1):
        at += 86400
    if at < time.time():
        return c.say("Эта дата уже прошла.")
    add_timer(c, at, (found.group(6) + "\n" + command).strip())


@cmd("таймеры", key="таймер", rank=1)
def timer_list(c):
    lines = [f"{t['id']}. {time.strftime('%d.%m %H:%M', time.gmtime(t['at'] + TZ_OFFSET * 3600))} — {esc(t['text'][:60])}"
             for t in c.c["timers"]]
    c.say("<b>⏰ Таймеры</b>\n" + ("\n".join(lines) or "нет"))


@cmd("-таймер", key="таймер", rank=1)
def timer_del(c):
    before = len(c.c["timers"])
    c.c["timers"] = [t for t in c.c["timers"] if str(t["id"]) != c.arg.strip()]
    c.say("Таймер удалён." if len(c.c["timers"]) < before else "Нет такого таймера.")


@cmd("сбросить таймеры", "удалить все таймеры", key="таймер", rank=2)
def timer_clear(c):
    c.c["timers"].clear()
    c.say("Все таймеры удалены.")


def fire_timers():
    now = time.time()
    with lock:
        due = [(cid, t) for cid, chat in data["chats"].items() for t in chat.get("timers", []) if t["at"] <= now]
        for cid, t in due:
            data["chats"][cid]["timers"].remove(t)
    for cid, t in due:
        msg = {"chat": {"id": int(cid), "type": "supergroup", "title": ""}, "from": t["user"], "message_id": None, "text": t["text"]}
        try:
            found = PREFIX.match(t["text"])
            if not run(msg, t["text"][found.end():] if found else t["text"], True):
                say(int(cid), "⏰ " + esc(t["text"]))
        except Exception as e:
            log.error("Ирис: таймер: %s", safe(e))
    if due:
        mark()


# =====================  КЛАНЫ И КРУЖКИ  =====================

def g_create(c, kind, word):
    first, _, desc = c.arg.partition("\n")
    name = first.strip()[:40]
    if not name:
        return c.say(f"Напиши: «создать {word} название» (описание со следующей строки).")
    groups = c.c[kind]
    if len(groups) >= 50:
        return c.say("Слишком много: удали ненужные.")
    if kind == "clans" and any(g["owner"] == c.uid for g in groups.values()):
        return c.say("Свой клан у тебя уже есть: можно создать только один.")
    for g in groups.values():
        if kind == "clans" and c.uid in g["members"]:
            g["members"].remove(c.uid)
    gid = next_id(c, kind)
    groups[str(gid)] = {"id": gid, "name": name, "desc": desc.strip()[:300], "owner": c.uid, "members": [c.uid],
                        "created": int(time.time())}
    c.say(f"Создан {word} №{gid} «{esc(name)}». Вступить: «!{word} вступить {gid}».")


def g_join(c, kind, word):
    group = c.c[kind].get(c.arg.strip())
    if not group:
        return c.say("Нет такого номера. Список смотри командой из раздела (кланы / кружки).")
    if c.uid in group["members"]:
        return c.say("Ты уже там.")
    if kind == "clans":
        for g in c.c[kind].values():
            if c.uid in g["members"]:
                g["members"].remove(c.uid)
    group["members"].append(c.uid)
    c.say(f"{tag(c.cid, c.uid)} вступил(а): {esc(group['name'])}.", reply=False)


def g_leave(c, kind, word):
    mine = [g for g in c.c[kind].values() if c.uid in g["members"] and (kind == "clans" or str(g["id"]) == c.arg.strip())]
    if not mine:
        return c.say("Не из чего выходить: укажи номер." if kind == "clubs" else "Ты не в клане.")
    group = mine[0]
    group["members"].remove(c.uid)
    if not group["members"]:
        c.c[kind].pop(str(group["id"]))
    elif group["owner"] == c.uid:
        group["owner"] = group["members"][0]
    c.say(f"Ты вышел(ла): {esc(group['name'])}.")


def g_list(c, kind, mine_only=False):
    groups = [g for g in c.c[kind].values() if not mine_only or c.uid in g["members"]]
    groups.sort(key=lambda g: -len(g["members"]))
    lines = [f"{g['id']}. <b>{esc(g['name'])}</b> — {len(g['members'])} уч., глава {tag(c.cid, g['owner'])}"
             + (f"\n   {esc(g['desc'])}" if g["desc"] else "") for g in groups[:30]]
    c.say("\n".join(lines) or "Пока ничего нет.")


def g_members(c, kind):
    group = c.c[kind].get(c.arg.strip()) or next((g for g in c.c[kind].values() if c.uid in g["members"]), None)
    if not group:
        return c.say("Не нашёл. Укажи номер.")
    c.say(f"<b>{esc(group['name'])}</b>\n" + "\n".join(tag(c.cid, uid) for uid in group["members"][:60]))


def g_delete(c, kind):
    group = c.c[kind].get(c.arg.strip()) if c.arg.strip() else next((g for g in c.c[kind].values() if g["owner"] == c.uid), None)
    if not group or (group["owner"] != c.uid and c.rank < 2):
        return c.say("Удалить можно свой или (модератору) любой по номеру.")
    c.c[kind].pop(str(group["id"]))
    c.say(f"«{esc(group['name'])}» удалён.")


cmd("создать клан", key="создание кланов")(lambda c: g_create(c, "clans", "клан"))
cmd("клан вступить", "+клан", key="вступление в кланы")(lambda c: g_join(c, "clans", "клан"))
cmd("выйти из клана", "-клан", key="вступление в кланы")(lambda c: g_leave(c, "clans", "клан"))
cmd("кланы", key="вызов списка кланов")(lambda c: g_list(c, "clans"))
cmd("мой клан", "участники клана", key="вызов участников клана")(lambda c: g_members(c, "clans"))
cmd("удалить клан", key="удаление кланов")(lambda c: g_delete(c, "clans"))
cmd("создать кружок", key="создание кружков")(lambda c: g_create(c, "clubs", "кружок"))
cmd("кружок вступить", "+кружок", key="вступление в кружки")(lambda c: g_join(c, "clubs", "кружок"))
cmd("выйти из кружка", "-кружок", key="вступление в кружки")(lambda c: g_leave(c, "clubs", "кружок"))
cmd("кружки", key="вызов списка кружков")(lambda c: g_list(c, "clubs"))
cmd("мои кружки", key="вызов списка кружков")(lambda c: g_list(c, "clubs", True))
cmd("участники кружка", key="вызов участников кружка")(lambda c: g_members(c, "clubs"))
cmd("удалить кружок", key="удаление кружков")(lambda c: g_delete(c, "clubs"))


# =====================  БРАКИ  =====================

def marriage_of(c, uid):
    return next((m for m in c.c["marriages"] if not m.get("ended") and uid in (m["a"], m["b"])), None)


def wed(c, a, b):
    c.c["marriages"].append({"a": a, "b": b, "since": int(time.time())})
    c.say(f"💍 {tag(c.cid, a)} и {tag(c.cid, b)} теперь в браке!", reply=False)


@cmd("брак", key="брак")
def marry(c):
    uid, name = c.target()
    if uid is None:
        return
    if uid == c.uid or uid == me.get("id"):
        return c.say("Так не получится.")
    if marriage_of(c, c.uid) or marriage_of(c, uid):
        return c.say("Кто-то из вас уже в браке.")
    proposals[c.cid] = {"from": c.uid, "to": uid, "time": time.time()}
    c.say(f"💌 {tag(c.cid, c.uid)} предлагает брак {mention(uid, name)}. Ответ: «брак да» или «брак нет».", reply=False)


@cmd("брак да", "брак нет", key="брак", bare=True)
def marry_answer(c):
    offer = proposals.get(c.cid)
    if not offer or offer["to"] != c.uid or time.time() - offer["time"] > 600:
        return NOT_MINE
    proposals.pop(c.cid, None)
    if c.phrase == "брак нет":
        return c.say(f"{tag(c.cid, c.uid)} отказал(а).", reply=False)
    if marriage_of(c, offer["from"]) or marriage_of(c, c.uid):
        return c.say("Кто-то уже женился.")
    wed(c, offer["from"], c.uid)


@cmd("развод", "!развод", key="брак")
def divorce(c):
    m = marriage_of(c, c.uid)
    if not m:
        return c.say("Ты не в браке.")
    m["ended"] = int(time.time())
    c.say("💔 Брак расторгнут.", reply=False)


@cmd("поженить пару", key="поженить пару", rank=2)
def force_wed(c):
    found = [int(m.group(3)) if m.group(3) else resolve(c.cid, m.group(1) or m.group(2)) for m in TARGET.finditer(c.arg)]
    found = [x for x in found if x]
    if len(found) != 2 or found[0] == found[1]:
        return c.say("Укажи двоих: «!поженить пару @первый @второй».")
    if marriage_of(c, found[0]) or marriage_of(c, found[1]):
        return c.say("Кто-то из них уже в браке.")
    wed(c, found[0], found[1])


@cmd("развести пару", key="развести пару", rank=2)
def force_divorce(c):
    uid, name = c.target()
    if uid is None:
        return
    m = marriage_of(c, uid)
    if not m:
        return c.say("Этот участник не в браке.")
    m["ended"] = int(time.time())
    c.say("💔 Брак расторгнут модератором.", reply=False)


@cmd("мой брак", "твой брак", key="брак", bare=True)
def my_marriage(c):
    uid, name = c.target(required=False, me_default=True)
    m = marriage_of(c, uid if uid is not None else c.uid)
    if not m:
        return c.say("Брака нет.")
    c.say(f"💍 {tag(c.cid, m['a'])} + {tag(c.cid, m['b'])}: вместе {(time.time() - m['since']) // 86400:.0f} дн. (с {when(m['since'])})")


@cmd("браки", key="вызов списка браков")
def marriages(c):
    live = [m for m in c.c["marriages"] if not m.get("ended")]
    lines = [f"{tag(c.cid, m['a'])} + {tag(c.cid, m['b'])} — {(time.time() - m['since']) // 86400:.0f} дн." for m in live[:40]]
    c.say("<b>💍 Браки чата</b>\n" + ("\n".join(lines) or "пока никого"))


@cmd("сброс браков", key="управление браками", rank=4)
def marriages_reset(c):
    for m in c.c["marriages"]:
        m.setdefault("ended", int(time.time()))
    c.say("Все браки расторгнуты.")


# =====================  РАЗВЛЕЧЕНИЯ  =====================

@cmd("пинг", "кинг", "пиу", "бот", key="пинг", bare=True)
def ping(c):
    c.say({"пинг": "Понг", "кинг": "Конг", "пиу": "Пау", "бот": "На месте"}[c.phrase])


@cmd("рандом", key="рандом")
def rand(c):
    nums = [int(x) for x in re.findall(r"-?\d+", c.arg)[:2]]
    low, high = (0, nums[0]) if len(nums) == 1 else (nums[0], nums[1]) if len(nums) == 2 else (0, 100)
    c.say(f"🎲 {random.randint(min(low, high), max(low, high))}")


@cmd("инфа", key="инфа")
def chance(c):
    c.say(f"Вероятность {random.randint(0, 100)}%" + (f": {esc(c.arg)}" if c.arg else ""))


@cmd("выбери", key="выбери")
def choose(c):
    options = [o.strip() for o in re.split(r"\s+или\s+|\n", c.arg) if o.strip()]
    if len(options) < 2:
        return c.say("Напиши так: «!выбери чай или кофе».")
    c.say("Выбираю: " + esc(random.choice(options)))


@cmd("данет", key="данет")
def yes_no(c):
    c.say(random.choice(["Да", "Нет", "Скорее да", "Скорее нет", "Неопределённо", "Даже не думай"]))


@cmd("жребий", key="жребий")
def lot(c):
    pool = {int(m.group(3)) if m.group(3) else resolve(c.cid, m.group(1) or m.group(2)) for m in TARGET.finditer(c.arg)}
    pool = [x for x in pool if x] or [int(u) for u in present(c)]
    if not pool:
        return c.say("Некого выбирать.")
    c.say(f"🎯 Жребий пал на {tag(c.cid, random.choice(pool))}")


@cmd("кто", key="кто")
def who(c):
    pool = [int(u) for u in present(c)]
    if not pool or not c.arg:
        return c.say("Напиши: «!кто сегодня самый добрый».")
    c.say(f"{tag(c.cid, random.choice(pool))} — {esc(c.arg)}")


@cmd("скажи", key="скажи", rank=0)
def say_it(c):
    if c.arg:
        say(c.cid, esc(c.arg[:1000]))
        delete(c.cid, c.mid)


@cmd("шипперим", key="шипперим")
def ship(c):
    pool = [int(u) for u in present(c)]
    found = [int(m.group(3)) if m.group(3) else resolve(c.cid, m.group(1) or m.group(2)) for m in TARGET.finditer(c.arg)]
    found = [x for x in found if x]
    if len(found) < 2:
        if len(pool) < 2:
            return c.say("Мало знакомых мне участников.")
        found = random.sample(pool, 2)
    c.say(f"💘 {tag(c.cid, found[0])} + {tag(c.cid, found[1])} = {random.randint(1, 100)}% совместимости", reply=False)


def outcome_text(spec):
    return {"none": "ничего", "kick": "кик", "ban": "бан " + human(spec.get("s")), "mute": "мут " + human(spec.get("s"))}[spec["t"]]


def parse_outcome(text):
    word = text.strip().lower()
    if word in ("0", "нет", "ничего"):
        return {"t": "none"}
    if word.startswith("кик"):
        return {"t": "kick"}
    for name, key, default in (("бан", "ban", 3600), ("мут", "mute", 600)):
        if word.startswith(name):
            seconds, _ = split_period(word[len(name):], default)
            return {"t": key, "s": seconds}
    return None


def apply_outcome(c, uid, game):
    """Наказание проигравшему; по умолчанию никакого (задаётся «!дуэли исход кик» и т. п.)."""
    spec = c.c["outcome"].get(game, {"t": "none"})
    if spec["t"] == "none":
        return ""
    try:
        if spec["t"] == "mute":
            restrict(c.cid, uid, spec["s"])
        elif spec["t"] == "ban":
            tg("banChatMember", chat_id=c.cid, user_id=uid, **({"until_date": int(time.time() + spec["s"])} if spec["s"] else {}))
        else:
            tg("banChatMember", chat_id=c.cid, user_id=uid)
            tg("unbanChatMember", chat_id=c.cid, user_id=uid, only_if_banned=True)
        return f"\nПроигравший: {outcome_text(spec)}."
    except Exception as e:
        return "\n" + explain(e)


def outcome_command(game):
    def handler(c):
        spec = parse_outcome(c.arg)
        if not spec:
            return c.say("Напиши: «0», «кик», «бан час», «бан навсегда» или «мут 10 минут».")
        c.c["outcome"][game] = spec
        c.say(f"Исход проигрыша: {outcome_text(spec)}.")
    return handler


cmd("дуэли исход", key="исход дуэли", rank=2)(outcome_command("duel"))
cmd("кубы исход", key="исход дуэли", rank=2)(outcome_command("cubes"))
cmd("рулетка исход", key="исход дуэли", rank=2)(outcome_command("roulette"))


@cmd("рулетка", "русская рулетка", "ирис рулетка", "клоуп рулетка", key="русская рулетка")
def roulette(c):
    if random.randint(1, 6) == 1:
        c.say(f"💥 Бах! {tag(c.cid, c.uid)} не повезло." + apply_outcome(c, c.uid, "roulette"), reply=False)
    else:
        c.say("🔫 Щёлк. Живой.")


def stat_row(c, game, uid):
    return c.c["stats"].setdefault(game, {}).setdefault(str(uid), [0, 0, 0])


def challenge(c, game, word):
    uid, name, rest, _m = find_target(c, c.arg) if c.arg or c.reply else (None, "", "", None)
    if uid == c.uid or uid == me.get("id"):
        return c.say("С собой играть нельзя.")
    old = games.get(c.cid)
    if old and time.time() - old["time"] < 300:
        return c.say("В чате уже идёт игра, подожди.")
    games[c.cid] = {"game": game, "a": c.uid, "b": uid, "turn": None, "aim": {}, "state": "pending", "time": time.time()}
    c.say(f"⚔️ {tag(c.cid, c.uid)} зовёт на {word} " + (tag(c.cid, uid) if uid else "любого желающего") +
          f". Принять: «{game} да», отказаться: «{game} нет».", reply=False)


cmd("дуэль", key="играть в дуэль")(lambda c: challenge(c, "дуэль", "дуэль"))
cmd("кубы", key="играть в дуэль")(lambda c: challenge(c, "кубы", "кубы"))
cmd("кто дуэль", key="играть в дуэль")(lambda c: challenge(c, "дуэль", "дуэль"))
cmd("кто кубы", key="играть в дуэль")(lambda c: challenge(c, "кубы", "кубы"))


@cmd("дуэль да", "кубы да", key="играть в дуэль", bare=True)
def game_accept(c):
    g = games.get(c.cid)
    word = c.phrase.split()[0]
    if not g or g["game"] != word or g["state"] != "pending" or c.uid == g["a"] or g["b"] not in (None, c.uid) \
            or time.time() - g["time"] > 300:
        return NOT_MINE
    g["b"], g["state"], g["time"] = c.uid, "play", time.time()
    if word == "дуэль":
        g["turn"] = random.choice([g["a"], g["b"]])
        return c.say(f"🔫 Дуэль {tag(c.cid, g['a'])} против {tag(c.cid, g['b'])}! Первым стреляет {tag(c.cid, g['turn'])}: "
                     "«выстрел» или «прицелиться» (повышает шанс следующего выстрела).", reply=False)
    games.pop(c.cid, None)
    try:
        first = tg("sendDice", chat_id=c.cid, emoji="🎲")["dice"]["value"]
        second = tg("sendDice", chat_id=c.cid, emoji="🎲")["dice"]["value"]
    except Exception as e:
        return c.say(explain(e))
    time.sleep(3.5)
    if first == second:
        return c.say(f"🎲 {first} : {second}. Ничья!", reply=False)
    win, lose = (g["a"], g["b"]) if first > second else (g["b"], g["a"])
    stat_row(c, "cubes", win)[0] += 1
    stat_row(c, "cubes", lose)[2] += 1
    c.say(f"🎲 {first} : {second}. Победил {tag(c.cid, win)}!" + apply_outcome(c, lose, "cubes"), reply=False)


@cmd("дуэль нет", "кубы нет", "дуэль отмена", "кубы отмена", key="играть в дуэль", bare=True)
def game_decline(c):
    g = games.get(c.cid)
    word = c.phrase.split()[0]
    if not g or g["game"] != word or c.uid not in (g["a"], g["b"]):
        return NOT_MINE
    games.pop(c.cid, None)
    c.say("Игра отменена.", reply=False)


@cmd("выстрел", "прицелиться", "сбросить прицел", key="играть в дуэль", bare=True)
def duel_move(c):
    g = games.get(c.cid)
    if not g or g["game"] != "дуэль" or g["state"] != "play" or g["turn"] != c.uid or time.time() - g["time"] > 900:
        return NOT_MINE
    other = g["b"] if c.uid == g["a"] else g["a"]
    if c.phrase == "сбросить прицел":
        g["aim"][c.uid] = 0
        return c.say("Прицел сброшен.")
    aim = g["aim"].get(c.uid, 0)
    if c.phrase == "прицелиться":
        g["aim"][c.uid] = min(3, aim + 1)
        g["turn"] = other
        return c.say(f"🎯 {tag(c.cid, c.uid)} целится (бонус {g['aim'][c.uid]}). Ход {tag(c.cid, other)}.", reply=False)
    g["aim"][c.uid] = 0
    if random.random() < 0.4 + 0.15 * aim:
        games.pop(c.cid, None)
        stat_row(c, "duel", c.uid)[0] += 1
        stat_row(c, "duel", other)[2] += 1
        return c.say(f"💥 {tag(c.cid, c.uid)} попал! Победа над {tag(c.cid, other)}." + apply_outcome(c, other, "duel"), reply=False)
    g["turn"] = other
    c.say(f"💨 {tag(c.cid, c.uid)} промахнулся. Ход {tag(c.cid, other)}.", reply=False)


def game_stats(c, game, title):
    rows = sorted(c.c["stats"].get(game, {}).items(), key=lambda item: (-item[1][0], item[1][2]))[:15]
    board(c, title + " (победы | ничьи | поражения)", [(uid, f"{w} | {d} | {l}") for uid, (w, d, l) in rows])


cmd("дуэли стата", key="статистика дуэлей")(lambda c: game_stats(c, "duel", "Дуэлянты"))
cmd("кубы стата", key="статистика дуэлей")(lambda c: game_stats(c, "cubes", "Кубы"))


# =====================  ГОЛОСОВАНИЯ И РОЗЫГРЫШИ (кнопки)  =====================

def gb_text(g):
    return (f"🗳 <b>Голосование за бан</b> {mention(g['target'], g['name'])}\n"
            f"Нужно голосов: {g['need']} · минимальный ранг: {g['min_rank']}\n"
            f"За бан: {len(g['yes'])} · За помилование: {len(g['no'])}")


def gb_markup(cid, g):
    return {"inline_keyboard": [[{"text": f"🔨 Забанить ({len(g['yes'])}/{g['need']})", "callback_data": f"gb|{cid}|{g['target']}|y"},
                                 {"text": f"🕊 Помиловать ({len(g['no'])}/{g['need']})", "callback_data": f"gb|{cid}|{g['target']}|n"}]]}


@cmd("гб", key="гб начать", rank=0)
def vote_ban(c):
    word = c.arg.lower().split()[0] if c.arg else ""
    if word == "список":
        lines = [f"{mention(g['target'], g['name'])}: {len(g['yes'])}/{g['need']}" for (cid, _), g in polls.items() if cid == c.cid]
        return c.say("<b>Голосования за бан</b>\n" + ("\n".join(lines) or "нет"))
    if word in ("стоп", "инфо"):
        c.arg = c.arg[len(word):]
    uid, name = c.target()
    if uid is None:
        return
    g = polls.get((c.cid, uid))
    if word == "стоп":
        if c.rank < 1:
            return c.say("Остановить голосование может модератор.")
        polls.pop((c.cid, uid), None)
        return c.say("Голосование остановлено.")
    if word == "инфо":
        return c.say(gb_text(g) if g else "Для него голосования нет.")
    if uid in (c.uid, me.get("id")):
        return c.say("Нельзя голосовать против себя или бота.")
    if rank_of(c.cid, {"id": uid}) >= 1:
        return c.say("Модераторов и админов голосованием не банят.")
    numbers = [int(x) for x in re.findall(r"\d+", c.arg)]
    need = max(2, min(numbers[0], 100)) if numbers else 5
    min_rank = min(numbers[1], 5) if len(numbers) > 1 else 0
    g = {"target": uid, "name": name, "need": need, "min_rank": min_rank, "yes": [], "no": [], "time": time.time()}
    polls[(c.cid, uid)] = g
    tg("sendMessage", chat_id=c.cid, text=gb_text(g), parse_mode="HTML", reply_markup=gb_markup(c.cid, g))


@cmd("+розыгрыш", key="розыгрыш", rank=1)
def raffle_new(c):
    numbers = re.findall(r"\d+", c.arg)
    need = int(numbers[0]) if numbers else 0
    if not 2 <= need <= 1000:
        return c.say("Напиши: «+розыгрыш 10» — сколько участников нужно набрать (2–1000).")
    r = {"need": need, "users": {}, "by": c.uid, "winner": None}
    raffles[c.cid] = r
    tg("sendMessage", chat_id=c.cid, text=raffle_text(r), parse_mode="HTML",
       reply_markup={"inline_keyboard": [[{"text": "🎁 Участвовать", "callback_data": f"rf|{c.cid}|j"}]]})


def raffle_text(r):
    return f"🎁 <b>Розыгрыш</b>\nУчастников: {len(r['users'])}/{r['need']}. Победитель выберется случайно, когда наберётся нужное число."


@cmd("розыгрыш статус", key="розыгрыш")
def raffle_status(c):
    r = raffles.get(c.cid)
    c.say(raffle_text(r) if r and not r["winner"] else "Активного розыгрыша нет.")


@cmd("победители розыгрыша", key="розыгрыш")
def raffle_winners(c):
    r = raffles.get(c.cid)
    c.say(f"🏆 Победитель: {tag(c.cid, r['winner'])}" if r and r["winner"] else "Победителей пока нет.")


def on_callback(cq):
    """Кнопки голосования и розыгрыша. True, если нажатие моё."""
    payload = cq.get("data") or ""
    if not payload.startswith(("gb|", "rf|")):
        return False
    parts, who_id = payload.split("|"), cq["from"]["id"]
    message = cq.get("message") or {}

    def answer(text=""):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        except Exception as e:
            log.warning("Ирис: ответ на кнопку: %s", safe(e))

    def edit(text, markup=None):
        try:
            extra = {"reply_markup": markup} if markup else {}
            tg("editMessageText", chat_id=int(parts[1]), message_id=message.get("message_id"), text=text,
               parse_mode="HTML", **extra)
        except Exception as e:
            log.warning("Ирис: правка сообщения: %s", safe(e))

    try:
        cid = int(parts[1])
        if parts[0] == "rf":
            r = raffles.get(cid)
            if not r or r["winner"]:
                return answer("Розыгрыш закончился") or True
            r["users"][str(who_id)] = full_name(cq["from"])
            C(cid)["users"].setdefault(str(who_id), {"first": time.time(), "n": 0, "d": {}})["name"] = full_name(cq["from"])
            if len(r["users"]) >= r["need"]:
                r["winner"] = int(random.choice(list(r["users"])))
                edit(f"🎁 <b>Розыгрыш завершён</b>\n🏆 Победитель: {tag(cid, r['winner'])} (участников: {len(r['users'])})")
            else:
                edit(raffle_text(r), {"inline_keyboard": [[{"text": "🎁 Участвовать", "callback_data": f"rf|{cid}|j"}]]})
            return answer("Ты участвуешь") or True
        target = int(parts[2])
        g = polls.get((cid, target))
        if not g:
            return answer("Голосование закончилось") or True
        if who_id == target:
            return answer("За себя голосовать нельзя") or True
        if rank_of(cid, cq["from"]) < g["min_rank"]:
            return answer(f"Нужен ранг {g['min_rank']}+") or True
        for side in ("yes", "no"):
            if who_id in g[side]:
                g[side].remove(who_id)
        g["yes" if parts[3] == "y" else "no"].append(who_id)
        if len(g["yes"]) >= g["need"]:
            polls.pop((cid, target), None)
            result = "🔨 Забанен по результатам голосования."
            try:
                tg("banChatMember", chat_id=cid, user_id=target)
            except Exception as e:
                result = explain(e)
            edit(gb_text(g) + "\n" + result)
        elif len(g["no"]) >= g["need"]:
            polls.pop((cid, target), None)
            edit(gb_text(g) + "\n🕊 Помилован.")
        else:
            edit(gb_text(g), gb_markup(cid, g))
        answer("Голос учтён")
    except Exception as e:
        log.error("Ирис: кнопка: %s", safe(e))
    return True


# =====================  ДОСТУП КОМАНД  =====================

def key_defaults():
    keys = {}
    for phrase, key, rank, bare, fn in REG:
        keys[key] = max(keys.get(key, 0), rank) if key in keys else rank
    return keys


@cmd("доступ команд", "дк", key="дк", rank=0)
def access_list(c):
    if c.arg and c.rank >= 4:
        return access_set(c)
    defaults = key_defaults()
    parts = []
    for key in sorted(defaults):
        need = int(c.c["dk"].get(key, defaults[key]))
        parts.append(f"{'❌' if need >= 6 else '✅'} {esc(key)}" + ("" if need in (0, 6) else f" ({need}+)"))
    c.say("<b>Доступ команд</b> (ранг, с которого доступно; 6 — выключено)\n" + " · ".join(parts)
          + "\n\nИзменить (ранг 4+): «!дк ключ ранг», «+дк ключ», «-дк ключ». Пример: «!дк бан 3».")


def set_access(c, key, rank):
    defaults = key_defaults()
    if key not in defaults:
        return c.say("Нет такой команды. Ключи смотри в «!дк».")
    if key == "дк":
        return c.say("Доступ к самой настройке менять нельзя.")
    c.c["dk"][key] = rank
    c.say(f"Доступ «{esc(key)}»: " + ("выключено." if rank >= 6 else "для всех." if rank == 0 else f"ранг {rank}+."))


def access_set(c):
    found = re.match(r"^(.*?)\s+([0-6])$", c.arg.strip())
    if not found:
        return c.say("Напиши: «!дк ключ ранг» (ранг 0–6).")
    set_access(c, found.group(1).lower(), int(found.group(2)))


@cmd("+дк", key="дк", rank=4)
def access_on(c):
    set_access(c, c.arg.lower(), 0)


@cmd("-дк", key="дк", rank=4)
def access_off(c):
    set_access(c, c.arg.lower(), 6)


@cmd("сброс команд", "сбросить дк", key="дк", rank=5)
def access_reset(c):
    c.c["dk"].clear()
    c.say("Доступ команд сброшен до стандартного.")


HELP = ("<b>Команды Cloup</b> (с «!» или «.» в начале; со знаком +/- можно без него)\n"
        "👮 <b>Модерация:</b> +модер [1-5], повысить/понизить, снять, кто админ, модер лог, варн, -варн, варны, мут 30м, -мут, муты, "
        "бан [срок], разбан, кик, банлист, причина, амнистия, созвать модеров\n"
        "⚙️ <b>Чат:</b> закреп, открепить, название, +описание чата, -чат/+чат, +чат ссылка, +правила, +приветствие, +ссылки/-ссылки, "
        "смс ид\n"
        "🧹 <b>Чистка:</b> -смс N, пург (ответом), список неактив, кик неактив 2 недели, список молчунов, кик молчунов\n"
        "👤 <b>Анкета:</b> +ник, +звание, +девиз, о себе, мой пол/город/др, кто я, кто ты, ид\n"
        "📊 <b>Статистика:</b> топ [10] [неделя|месяц|вся], моя стата, олды, новички, чат инфо, созвать всех\n"
        "⭐ <b>Репутация и награды:</b> + / ++ / +5 (ответом), рейтинг, наградить 3 @ник, награды, снять награду\n"
        "🔖 <b>Закладки и заметки:</b> +закладка, чатбук, +заметка, заметки, заметка название\n"
        "⏰ <b>Таймеры:</b> таймер через 30 минут / таймер на 25.12.26 18:00 (команда со следующей строки), таймеры\n"
        "🏠 <b>Кланы и кружки:</b> создать клан, клан вступить N, кланы, мой клан, создать кружок, кружки\n"
        "💍 <b>Браки:</b> брак @ник, брак да/нет, развод, мой брак, браки\n"
        "🎲 <b>Игры:</b> рулетка, дуэль @ник, кубы @ник, выстрел, дуэли стата, рандом, инфа, выбери А или Б, данет, жребий, кто, шипперим\n"
        "🗳 <b>Голосования:</b> гб @ник (за бан кнопками), +розыгрыш N\n"
        "🔐 <b>Доступ:</b> дк (список), «!дк бан 3», +дк, -дк\n"
        "Цель — ответ на сообщение, @ник или id. Срок: 30м, 2ч, 1д, 1 месяц, навсегда.")


@cmd("команды", "помощь ирис", "помощь клоуп", "клоуп", key="команды", bare=False)
def help_cmd(c):
    c.say(HELP)


# =====================  ФОНОВАЯ РАБОТА  =====================

REG.sort(key=lambda item: -len(item[0]))


def background():
    ticks = 0
    while True:
        time.sleep(5)
        ticks += 1
        try:
            fire_timers()
            if dirty and ticks % 4 == 0:
                save()
        except Exception as e:
            log.error("Ирис: фон: %s", safe(e))


def start():
    threading.Thread(target=background, daemon=True).start()
