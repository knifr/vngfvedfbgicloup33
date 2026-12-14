"""Мафия в группах. Набор по кнопке, роли и ночные ходы в личке, обсуждение и голосование в чате.

Команды: /mafia (набор), /mafiastatus, /mafiastop, /mafiarules. Также «!мафия» и «.мафия».
Игры хранятся в памяти: после перезапуска бота идущая партия пропадает."""
import collections
import html
import os
import random
import re
import threading
import time

from core import ALLOWED_USERS, OWNER_ID, is_owner, log, me, safe, tg

MIN_PLAYERS = int(os.environ.get("MAFIA_MIN", "4"))
MAX_PLAYERS = int(os.environ.get("MAFIA_MAX", "20"))
NIGHT_SECONDS = int(os.environ.get("MAFIA_NIGHT", "60"))
DAY_SECONDS = int(os.environ.get("MAFIA_DAY", "120"))
VOTE_SECONDS = int(os.environ.get("MAFIA_VOTE", "45"))
LOBBY_SECONDS = int(os.environ.get("MAFIA_LOBBY", "900"))

games = {}  # id чата -> игра
lock = threading.RLock()

ROLES = {
    "mafia": "🔫 Мафия", "civil": "👤 Мирный житель", "doctor": "💉 Доктор", "sheriff": "🕵️ Комиссар",
}
ROLE_TEXT = {
    "mafia": "Ночью вместе с другими мафиози выбираешь, кого убить. Днём прикидывайся мирным и не попадись. "
             "Ты выиграешь, когда мафии станет не меньше, чем остальных.",
    "civil": "Ночью ты спишь. Днём обсуждай, ищи мафию и голосуй. Ты выиграешь, когда вся мафия будет выбита.",
    "doctor": "Каждую ночь лечишь одного игрока (можно себя). Нельзя лечить одного и того же две ночи подряд. "
              "Если мафия выбрала его, он выживет.",
    "sheriff": "Каждую ночь проверяешь одного игрока: узнаешь, мафия он или нет. Используй знания с умом: "
               "если тебя раскроют, ты следующая жертва.",
}
RULES_TEXT = (
    "🎭 <b>Мафия: правила</b>\n\n"
    "Город против мафии. Роли получаешь в личке: 🔫 мафия, 💉 доктор, 🕵️ комиссар, 👤 мирные.\n\n"
    "🌙 <b>Ночь</b>: мафия выбирает жертву, доктор лечит, комиссар проверяет. Ходы приходят в личку кнопками.\n"
    "☀️ <b>День</b>: объявляю, кого убили, и вы обсуждаете. Мёртвые молчат, это честное слово!\n"
    "🗳 <b>Голосование</b>: кнопками выбираете, кого казнить. Побеждает больше голосов; ничья или «пропустить» — "
    "никого не казним.\n\n"
    "🏆 Мирные выигрывают, когда вся мафия выбита. Мафия — когда её не меньше, чем остальных.\n\n"
    f"Играть можно от {MIN_PLAYERS} до {MAX_PLAYERS} человек. Мафии: 1 на каждые три игрока.\n"
    "Чтобы вступить, нажми «Вступить» и запусти меня в личке: иначе я не смогу прислать роль."
)
NIGHT_LINES = (
    "🌙 Город засыпает… Только фонари мигают, а где-то в темноте щёлкают затворы.",
    "🌙 Наступила ночь. Улицы пусты, окна гаснут одно за другим… Кто-то не спит.",
    "🌙 Тишина. Слишком тихо. Ночь накрывает город, и мафия выходит на охоту.",
)
SAVED_LINES = (
    "🎉 Утро! Мафия стреляла, но доктор успел вовремя. Никто не погиб!",
    "😮‍💨 Фух! Ночью кого-то пытались убрать, но его спасли. Все живы!",
)
QUIET_LINES = (
    "😴 Утро! Ночь прошла тихо: никто не погиб. Мафия, видимо, проспала.",
    "🌅 Все проснулись живыми. Подозрительно спокойная ночь…",
)


def esc(text):
    return html.escape(str(text))


def mention(uid, player):
    return f'<a href="tg://user?id={uid}">{esc(player["name"])}</a>'


def full_name(user):
    name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
    return (name or user.get("username") or "Игрок")[:40]


def say(chat_id, text, markup=None):
    extra = {"reply_markup": markup} if markup else {}
    return tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
              disable_web_page_preview=True, **extra)


def edit(chat_id, message_id, text, markup=None):
    try:
        extra = {"reply_markup": markup if markup is not None else {"inline_keyboard": []}}
        tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
           disable_web_page_preview=True, **extra)
    except Exception as e:
        if "not modified" not in str(e):
            log.warning("Мафия: правка сообщения: %s", safe(e))


def dm(uid, text, markup=None):
    try:
        say(uid, text, markup)
        return True
    except Exception as e:
        log.warning("Мафия: не написал игроку %s: %s", uid, safe(e))
        return False


def alive(game, role=None, exclude=None):
    return [(uid, p) for uid, p in game["players"].items()
            if p["alive"] and (role is None or p["role"] == role) and uid != exclude]


def can_manage(game, user, chat_id):
    if user.get("id") == game["host"] or is_owner(user):
        return True
    try:
        return tg("getChatMember", chat_id=chat_id, user_id=user["id"]).get("status") in ("administrator", "creator")
    except Exception:
        return False


# ---------- набор игроков

def lobby_text(game):
    names = [f"{i}. {mention(uid, p)}" for i, (uid, p) in enumerate(game["players"].items(), 1)]
    return (f"🎭 <b>Мафия: набор игроков</b>\n"
            f"Собирает: {mention(game['host'], game['host_info'])}\n\n"
            f"Игроков: {len(game['players'])} (нужно {MIN_PLAYERS}–{MAX_PLAYERS})\n"
            + ("\n".join(names) if names else "пока никого") +
            "\n\nЖми «Вступить» → в личке со мной нажми «Запустить»: так я смогу прислать твою роль.")


def lobby_markup(game):
    username = me.get("username", "")
    return {"inline_keyboard": [
        [{"text": "🎭 Вступить", "url": f"https://t.me/{username}?start=mf{game['chat']}"}],
        [{"text": "▶️ Начать игру", "callback_data": f"mf:go:{game['chat']}"},
         {"text": "🚪 Выйти", "callback_data": f"mf:lv:{game['chat']}"}],
        [{"text": "✖️ Отменить набор", "callback_data": f"mf:x:{game['chat']}"}],
    ]}


def refresh_lobby(game):
    if game.get("lobby_msg"):
        edit(game["chat"], game["lobby_msg"], lobby_text(game), lobby_markup(game))


def new_lobby(chat_id, user):
    with lock:
        if chat_id in games:
            return "Игра уже идёт. Смотри /mafiastatus, остановить — /mafiastop."
        if not me.get("username"):
            return "У бота нет username, не могу собрать игру."
        game = {"chat": chat_id, "host": user["id"], "host_info": {"name": full_name(user)}, "players": {},
                "phase": "lobby", "deadline": time.time() + LOBBY_SECONDS, "round": 0, "lobby_msg": None,
                "kills": {}, "heal": None, "check": None, "last_heal": None, "acted": set(), "votes": {},
                "vote_msg": None, "skip": set(), "day_msg": None}
        games[chat_id] = game
        sent = say(chat_id, lobby_text(game), lobby_markup(game))
        game["lobby_msg"] = sent["message_id"]
    return ""


def join_from_private(chat_id, user):
    """Игрок нажал «Вступить» и запустил бота. Ответ ему в личку."""
    with lock:
        game = games.get(chat_id)
        if not game or game["phase"] != "lobby":
            return "Набор в эту игру уже закрыт или её нет. Попроси в чате новую: /mafia"
        if user["id"] in game["players"]:
            return "Ты уже в игре ✅ Жди, пока начнут."
        if len(game["players"]) >= MAX_PLAYERS:
            return "Мест больше нет 😔"
        game["players"][user["id"]] = {"name": full_name(user), "role": None, "alive": True}
        refresh_lobby(game)
        count = len(game["players"])
    return f"🎭 Ты в игре! Игроков: {count}. Роль пришлю здесь, когда начнём. Возвращайся в чат 😉"


# ---------- роли и ночь

def assign_roles(game):
    ids = list(game["players"])
    random.shuffle(ids)
    mafia = max(1, len(ids) // 3)
    rest = len(ids) - mafia
    roles = ["mafia"] * mafia
    if rest >= 2:
        roles.append("sheriff")
    if rest >= 3:
        roles.append("doctor")
    roles += ["civil"] * (len(ids) - len(roles))
    for uid, role in zip(ids, roles):
        game["players"][uid].update(role=role, alive=True)


def start_game(game):
    """Раздаёт роли и начинает первую ночь. Возвращает текст ошибки или None."""
    assign_roles(game)
    team = [p["name"] for p in game["players"].values() if p["role"] == "mafia"]
    failed = []
    for uid, p in game["players"].items():
        text = f"Твоя роль: <b>{ROLES[p['role']]}</b>\n\n{ROLE_TEXT[p['role']]}"
        if p["role"] == "mafia" and len(team) > 1:
            text += "\n\nТвоя банда: " + ", ".join(esc(n) for n in team)
        if not dm(uid, text):
            failed.append(p["name"])
    if failed:
        for p in game["players"].values():
            p["role"] = None
        return ("Не смог написать в личку: " + ", ".join(failed) +
                ". Пусть нажмут «Вступить», запустят меня и разблокируют, потом снова «Начать игру».")
    game["phase"] = "night"
    say(game["chat"], f"🎬 <b>Игра началась!</b> Игроков: {len(game['players'])}, мафии: {len(team)}. "
                      "Роли разосланы в личку 📩")
    begin_night(game)
    return None


def target_markup(game, kind, targets):
    rows = [[{"text": p["name"], "callback_data": f"mf:{kind}:{game['chat']}:{uid}"}] for uid, p in targets]
    return {"inline_keyboard": rows}


def begin_night(game):
    game.update(phase="night", deadline=time.time() + NIGHT_SECONDS, kills={}, heal=None, check=None,
                acted=set())
    game["round"] += 1
    say(game["chat"], f"{random.choice(NIGHT_LINES)}\n\n<b>Ночь {game['round']}.</b> Мафия, доктор и комиссар: "
                      f"ходы у меня в личке ({NIGHT_SECONDS} сек). Остальные сидят тихо 🤫")
    for uid, p in alive(game):
        if p["role"] == "mafia":
            targets, kind, title = [t for t in alive(game) if t[1]["role"] != "mafia"], "k", "🔫 Кого убираем этой ночью?"
        elif p["role"] == "doctor":
            targets = [t for t in alive(game) if t[0] != game["last_heal"]]
            kind, title = "h", "💉 Кого лечим этой ночью?"
        elif p["role"] == "sheriff":
            targets, kind, title = alive(game, exclude=uid), "c", "🕵️ Кого проверяем этой ночью?"
        else:
            continue
        if not targets or not dm(uid, title, target_markup(game, kind, targets)):
            game["acted"].add(uid)  # написать не вышло: не ждём его ход


def night_done(game):
    need = [uid for uid, p in alive(game) if p["role"] in ("mafia", "doctor", "sheriff")]
    return all(uid in game["acted"] for uid in need)


def act_night(game, user, kind, target, message):
    """Ход ночью. Возвращает (текст-ответ на кнопку, показывать ли как предупреждение)."""
    uid = user["id"]
    player = game["players"].get(uid)
    role = {"k": "mafia", "h": "doctor", "c": "sheriff"}[kind]
    if game["phase"] != "night":
        return "Сейчас не ночь", True
    if not player or not player["alive"] or player["role"] != role:
        return "Это не твоё действие", True
    if uid in game["acted"]:
        return "Ты уже сходил этой ночью", True
    victim = game["players"].get(target)
    if not victim or not victim["alive"]:
        return "Этот игрок уже выбыл", True
    if kind == "k" and victim["role"] == "mafia":
        return "Своих не трогаем", True
    if kind == "h" and target == game["last_heal"]:
        return "Одного и того же две ночи подряд лечить нельзя", True
    if kind == "c" and target == uid:
        return "Себя проверять незачем", True
    game["acted"].add(uid)
    chat_id = message["chat"]["id"]
    if kind == "k":
        game["kills"][uid] = target
        result = f"🔫 Твой выбор: {esc(victim['name'])}"
        for other, p in alive(game, "mafia", exclude=uid):
            dm(other, f"🔫 {esc(player['name'])} выбрал(а): {esc(victim['name'])}")
    elif kind == "h":
        game["heal"] = target
        result = f"💉 Лечишь: {esc(victim['name'])}"
    else:
        game["check"] = target
        verdict = "🔫 <b>МАФИЯ!</b>" if victim["role"] == "mafia" else "👍 Мирный (не мафия)"
        result = f"🕵️ {esc(victim['name'])}: {verdict}"
    edit(chat_id, message["message_id"], result)
    if night_done(game):
        finish_night(game)
    return "Принято", False


def kill(game, uid):
    game["players"][uid]["alive"] = False
    p = game["players"][uid]
    return f"{mention(uid, p)} ({ROLES[p['role']]})"


def finish_night(game):
    victim = None
    if game["kills"]:
        counts = collections.Counter(game["kills"].values())
        top = max(counts.values())
        victim = random.choice([t for t, c in counts.items() if c == top])
    saved = victim is not None and victim == game["heal"]
    game["last_heal"] = game["heal"]
    if victim and not saved:
        text = f"☀️ <b>Утро {game['round']}.</b> Этой ночью убит: {kill(game, victim)} 💀"
    else:
        text = f"☀️ <b>Утро {game['round']}.</b> " + random.choice(SAVED_LINES if saved else QUIET_LINES)
    say(game["chat"], text)
    if not check_win(game):
        begin_day(game)


# ---------- день и голосование

def status_lines(game):
    return "\n".join(f"• {mention(uid, p)}" for uid, p in alive(game))


def begin_day(game):
    game.update(phase="day", deadline=time.time() + DAY_SECONDS, skip=set())
    markup = {"inline_keyboard": [[{"text": "⏭ К голосованию", "callback_data": f"mf:sk:{game['chat']}"}]]}
    sent = say(game["chat"], f"💬 <b>Обсуждение</b> ({DAY_SECONDS} сек). Живые:\n{status_lines(game)}\n\n"
                             "Спорьте, обвиняйте, оправдывайтесь! Когда больше половины нажмут кнопку, "
                             "начнём голосовать раньше.", markup)
    game["day_msg"] = sent["message_id"]


def skip_day(game, uid):
    if game["phase"] != "day":
        return "Обсуждение уже закончилось", True
    if uid not in dict(alive(game)):
        return "Мёртвые не голосуют", True
    game["skip"].add(uid)
    need = len(alive(game)) // 2 + 1
    if len(game["skip"]) >= need:
        begin_vote(game)
        return "Начинаем голосование", False
    return f"Готовы голосовать: {len(game['skip'])}/{need}", False


def vote_text(game, final=""):
    lines = []
    tally = collections.Counter(game["votes"].values())
    for target, count in tally.most_common():
        name = "пропустить" if target == 0 else esc(game["players"][target]["name"])
        lines.append(f"• {name}: {count}")
    voted = len(game["votes"])
    return (f"🗳 <b>Голосование</b>: кого казнить? Проголосовали {voted}/{len(alive(game))}\n"
            + ("\n".join(lines) if lines else "пока голосов нет") + (f"\n\n{final}" if final else ""))


def vote_markup(game):
    rows = [[{"text": p["name"], "callback_data": f"mf:v:{game['chat']}:{uid}"}] for uid, p in alive(game)]
    rows.append([{"text": "🤷 Никого не казним", "callback_data": f"mf:v:{game['chat']}:0"}])
    return {"inline_keyboard": rows}


def begin_vote(game):
    game.update(phase="vote", deadline=time.time() + VOTE_SECONDS, votes={})
    sent = say(game["chat"], vote_text(game) + f"\n\nУ вас {VOTE_SECONDS} сек.", vote_markup(game))
    game["vote_msg"] = sent["message_id"]
    if game.get("day_msg"):
        edit(game["chat"], game["day_msg"], "💬 Обсуждение окончено.")


def cast_vote(game, uid, target):
    if game["phase"] != "vote":
        return "Голосование закончилось", True
    if uid not in dict(alive(game)):
        return "Мёртвые не голосуют", True
    if target != 0 and (target not in game["players"] or not game["players"][target]["alive"]):
        return "Этот игрок уже выбыл", True
    if target == uid:
        return "За себя голосовать нельзя", True
    game["votes"][uid] = target
    edit(game["chat"], game["vote_msg"], vote_text(game) + f"\n\nОсталось до {int(game['deadline'] - time.time())} сек.",
         vote_markup(game))
    if len(game["votes"]) >= len(alive(game)):
        finish_vote(game)
    return "Голос принят", False


def finish_vote(game):
    tally = collections.Counter(game["votes"].values())
    result = "🤷 Город не договорился: никого не казнили."
    if tally:
        top = max(tally.values())
        leaders = [t for t, c in tally.items() if c == top]
        if len(leaders) == 1 and leaders[0] != 0:
            result = f"⚖️ Город решил: казнён {kill(game, leaders[0])} ⚰️"
    edit(game["chat"], game["vote_msg"], vote_text(game, result))
    if not check_win(game):
        begin_night(game)


# ---------- конец игры

def check_win(game):
    mafia = len(alive(game, "mafia"))
    others = len(alive(game)) - mafia
    if mafia == 0:
        end_game(game, "civil")
    elif mafia >= others:
        end_game(game, "mafia")
    else:
        return False
    return True


def end_game(game, winner):
    game["phase"] = "over"
    games.pop(game["chat"], None)
    title = "🏆 <b>Победили мирные жители!</b> Вся мафия выбита 🎉" if winner == "civil" else \
        "🔫 <b>Победила мафия!</b> Город пал 😈"
    roles = "\n".join(f"{'💀' if not p['alive'] else '✅'} {mention(uid, p)}: {ROLES[p['role']]}"
                      for uid, p in game["players"].items())
    say(game["chat"], f"{title}\n\n<b>Кто кем был:</b>\n{roles}\n\nЕщё раунд? /mafia")


def stop_game(chat_id, user):
    with lock:
        game = games.get(chat_id)
        if not game:
            return "Сейчас нет ни игры, ни набора."
        if not can_manage(game, user, chat_id):
            return "Остановить может тот, кто собрал игру, или админ."
        games.pop(chat_id, None)
        if game["phase"] == "lobby" and game.get("lobby_msg"):
            edit(chat_id, game["lobby_msg"], "✖️ Набор в мафию отменён.")
        elif game["phase"] != "lobby":
            roles = "\n".join(f"{mention(uid, p)}: {ROLES.get(p['role'], '—')}" for uid, p in game["players"].items())
            return f"🛑 Игра остановлена. Роли были такие:\n{roles}"
    return "Набор отменён."


def status(chat_id):
    with lock:
        game = games.get(chat_id)
        if not game:
            return "Игры нет. Начать набор: /mafia"
        phase = {"lobby": "набор игроков", "night": "ночь", "day": "обсуждение", "vote": "голосование"}[game["phase"]]
        left = max(0, int(game["deadline"] - time.time()))
        if game["phase"] == "lobby":
            return f"🎭 Идёт {phase}. Игроков: {len(game['players'])}. Закроется через {left // 60} мин."
        return (f"🎭 Идёт игра: {phase}, раунд {game['round']}, осталось {left} сек.\n"
                f"Живые ({len(alive(game))}):\n{status_lines(game)}")


# ---------- события Telegram

def on_callback(cq):
    """Кнопки игры (данные mf:...). True, если нажатие моё."""
    data = cq.get("data") or ""
    if not data.startswith("mf:"):
        return False
    user, message = cq["from"], cq.get("message") or {}

    def answer(text="", alert=False):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text[:190], show_alert=alert)
        except Exception as e:
            log.warning("Мафия: ответ на кнопку: %s", safe(e))

    try:
        if ALLOWED_USERS and str(user.get("id")) not in ALLOWED_USERS:
            answer("Нет доступа", True)
            return True
        parts = data.split(":")
        action, chat_id = parts[1], int(parts[2])
        with lock:
            game = games.get(chat_id)
            if not game:
                answer("Игра уже закончилась", True)
                return True
            if action in ("go", "x", "lv"):
                answer(*lobby_action(game, action, user))
            elif action in ("k", "h", "c"):
                answer(*act_night(game, user, action, int(parts[3]), message))
            elif action == "v":
                answer(*cast_vote(game, user["id"], int(parts[3])))
            elif action == "sk":
                answer(*skip_day(game, user["id"]))
            else:
                answer()
    except Exception as e:
        log.error("Мафия: кнопка: %s", safe(e))
        answer("Что-то пошло не так")
    return True


def lobby_action(game, action, user):
    if game["phase"] != "lobby":
        return "Набор уже закрыт", True
    if action == "lv":
        if game["players"].pop(user["id"], None) is None:
            return "Тебя и не было в игре", True
        refresh_lobby(game)
        return "Ты вышел из игры", False
    if not can_manage(game, user, game["chat"]):
        return "Это может сделать тот, кто собрал игру, или админ", True
    if action == "x":
        games.pop(game["chat"], None)
        edit(game["chat"], game["lobby_msg"], "✖️ Набор в мафию отменён.")
        return "Отменено", False
    if len(game["players"]) < MIN_PLAYERS:
        return f"Мало игроков: нужно минимум {MIN_PLAYERS}", True
    error = start_game(game)
    if error:
        return error[:190], True
    edit(game["chat"], game["lobby_msg"], "🎬 Игра началась! Играют: " +
         ", ".join(mention(uid, p) for uid, p in game["players"].items()))
    return "Поехали!", False


COMMAND = re.compile(r"^[/!.](?:mafia|мафия)(stop|rules|status|стоп|правила|статус)?(?:@(\w+))?(?![\w@])(?:\s+(\S+))?", re.I)
START = re.compile(r"^/start(?:@\w+)?\s+mf(-?\d+)\s*$")
SUBS = {"stop": "stop", "стоп": "stop", "конец": "stop", "rules": "rules", "правила": "rules",
        "status": "status", "статус": "status"}


def process(msg):
    """True, если сообщение относится к мафии и ответ уже отправлен."""
    text = (msg.get("text") or "").strip()
    user = msg.get("from") or {}
    if not text or user.get("is_bot") or msg.get("sender_chat"):
        return False
    chat_id, kind = msg["chat"]["id"], msg["chat"]["type"]
    try:
        if kind == "private":
            found = START.match(text)
            if not found:
                return False
            if ALLOWED_USERS and str(user.get("id")) not in ALLOWED_USERS and str(user.get("id")) != OWNER_ID:
                return False
            say(chat_id, join_from_private(int(found[1]), user))
            return True
        found = COMMAND.match(text)
        if not found:
            return False
        if found[2] and found[2].lower() != me.get("username", "").lower():
            return False  # команда для другого бота
        if ALLOWED_USERS and str(user.get("id")) not in ALLOWED_USERS and str(user.get("id")) != OWNER_ID:
            return False
        sub = SUBS.get((found[1] or found[3] or "").lower())
        if sub == "stop":
            reply = stop_game(chat_id, user)
        elif sub == "rules":
            reply = RULES_TEXT
        elif sub == "status":
            reply = status(chat_id)
        else:
            reply = new_lobby(chat_id, user)
        if reply:
            say(chat_id, reply)
        return True
    except Exception as e:
        log.error("Мафия: %s", safe(e))
        return False


def tick():
    """Раз в несколько секунд: когда вышло время, игра идёт дальше."""
    now = time.time()
    with lock:
        for game in list(games.values()):
            if now < game["deadline"]:
                continue
            try:
                if game["phase"] == "lobby":
                    games.pop(game["chat"], None)
                    edit(game["chat"], game["lobby_msg"], "⌛ Набор в мафию закрыт: никто не начал игру.")
                elif game["phase"] == "night":
                    finish_night(game)
                elif game["phase"] == "day":
                    begin_vote(game)
                elif game["phase"] == "vote":
                    finish_vote(game)
            except Exception as e:
                log.error("Мафия: таймер: %s", safe(e))
                games.pop(game["chat"], None)
