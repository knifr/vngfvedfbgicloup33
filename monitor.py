"""Журнал того, что делает бот, для страницы наблюдения /panel. Всё в оперативной памяти."""
import collections
import contextlib
import hashlib
import hmac
import itertools
import logging
import threading
import time

import core

events = collections.deque(maxlen=400)
counts = collections.Counter()
started = time.time()
context = threading.local()
lock = threading.Lock()
numbers = itertools.count(1)
LINK_LIFETIME = 24 * 3600


def hide_secrets(text):
    import billing  # личные ключи людей тоже не должны попасть в журнал
    for secret in (core.BOT_TOKEN, core.GROQ_API_KEY, core.CF_API_TOKEN, core.AUDD_TOKEN,
                   core.WEBHOOK_SECRET, *billing.secret_keys()):
        if secret and len(secret) > 3:
            text = text.replace(secret, "***")
    return text


def record(kind, chat_id=None, text="", ask="", who=""):
    chat = core.state["chats"].get(str(chat_id), {})
    with lock:
        counts[kind] += 1
        events.append({"id": next(numbers), "at": time.time(), "kind": kind,
                       "chat": chat.get("title") or (str(chat_id) if chat_id else ""),
                       "text": hide_secrets(str(text))[:600], "ask": hide_secrets(str(ask))[:300],
                       "who": str(who)[:60]})


@contextlib.contextmanager
def doing(**info):
    """Запоминает, из-за чего бот сейчас что-то отправляет."""
    before = getattr(context, "info", {})
    context.info = info
    try:
        yield
    finally:
        context.info = before


def on_sent(method, params):
    if not method.startswith("send") or method == "sendChatAction":
        return
    info = getattr(context, "info", {})
    try:
        chat_id = int(params.get("chat_id"))
    except (TypeError, ValueError):
        return
    text = params.get("text") or params.get("caption") or ""
    label = {"sendPhoto": "[картинка]", "sendAudio": "[аудио]", "sendVoice": "[голосовое]",
             "sendDocument": "[файл]"}.get(method, "")
    ask = info.get("ask", "")
    # чужие личные переписки не показываем: только сам факт ответа
    if chat_id > 0 and not (info.get("owner") or str(chat_id) == core.OWNER_ID):
        text, label, ask, who = "личное сообщение скрыто", "", "", "личка"
    else:
        who = info.get("who", "")
    kind = info.get("kind") or ("боту" if info.get("bot") else "ответ" if info.get("ask") else "сам")
    record(kind, chat_id, f"{label} {text}".strip(), ask, who)


class Problems(logging.Handler):
    def emit(self, entry):
        try:
            record("проблема", text=entry.getMessage())
        except Exception:  # журнал не должен ронять бота
            pass


core.log.addHandler(Problems(level=logging.WARNING))
core.sent_hooks.append(on_sent)


def sign(expires):
    return hmac.new(core.BOT_TOKEN.encode(), f"panel:{expires}".encode(), hashlib.sha256).hexdigest()


def link():
    """Ссылка на страницу наблюдения, действует сутки. Ключ в #, в логи сервера не попадает."""
    expires = int(time.time()) + LINK_LIFETIME
    return f"{core.PUBLIC_URL}/panel#k={expires}.{sign(expires)}"


def check_key(key):
    expires, _, signature = str(key).partition(".")
    if not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(sign(int(expires)).encode(), signature.encode())


def snapshot():
    with core.state_lock:
        chats = [(i, dict(c)) for i, c in core.state["chats"].items()]
        reminders = len(core.state["reminders"])
    rows = []
    for key, chat in chats:
        chat_id = int(key)
        group = chat_id < 0
        with core.log_lock:
            seen = len(core.chat_log.get(chat_id, ()))
            bots = list(core.known_bots.get(chat_id, {}).values())
        rows.append({"title": (chat["title"] or key) if group else "Личный чат", "group": group,
                     "style": chat["style"] or core.DEFAULT_STYLE, "talk": chat["talk"],
                     "seen": seen, "bots": bots, "last": chat["last"]})
    with lock:
        feed, totals = list(events)[::-1], dict(counts)
    return {"version": core.VERSION, "now": time.time(), "started": started,
            "model": core.last_model.get("text", ""), "reminders": reminders,
            "backup": core.backup_enabled(), "draw": bool(core.CF_ACCOUNT_ID and core.CF_API_TOKEN),
            "counts": totals, "chats": sorted(rows, key=lambda r: -r["last"]), "events": feed}
