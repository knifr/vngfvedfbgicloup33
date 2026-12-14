"""Баны. Владелец банит человека на несколько дней или навсегда (админка или команды /ban и /unban).
Нейросеть сама никого не банит: если человек несёт бессмыслицу, спамит или оскорбляет, она ставит флаг,
и владелец решает. Забаненный видит экран «вас забанили» со ссылкой «причина бана»."""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import threading
import time

import core
from core import DEVELOPER, PUBLIC_URL, TZ_OFFSET, is_owner, log, safe, tg

HERE = os.path.dirname(os.path.abspath(__file__))
_billing_file = os.environ.get("BILLING_FILE") or os.path.join(HERE, "billing.json")
# Лежит рядом с billing.json: подключи Disk, иначе баны сбросятся при деплое
FILE = os.environ.get("BANS_FILE") or os.path.join(os.path.dirname(_billing_file), "bans.json")
MAX_FLAGS = 300

lock = threading.RLock()
data = {"bans": {}, "flags": [], "counts": {}}
notified = {}   # когда человеку последний раз писали про бан (чтобы не спамить)
MARK = re.compile(r"\s*\[\[\s*(?:ФЛАГ|FLAG)\s*:?\s*(.*?)\]\]\s*", re.I | re.S)


def load():
    try:
        with open(FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        data["bans"] = loaded.get("bans", {})
        data["flags"] = loaded.get("flags", [])
        data["counts"] = loaded.get("counts", {})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("bans.json не прочитан: %s", safe(e))


def save():
    try:
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, FILE)
    except Exception as e:
        log.warning("bans.json не записан: %s", safe(e))


def date_text(ts):
    return time.strftime("%d.%m %H:%M", time.gmtime(ts + TZ_OFFSET * 3600))


def left_text(until):
    """«3 дн.», «5 ч.», «20 мин.» или «навсегда»."""
    if not until:
        return "навсегда"
    seconds = max(0, until - time.time())
    if seconds >= 86400:
        return f"{round(seconds / 86400)} дн."
    if seconds >= 3600:
        return f"{round(seconds / 3600)} ч."
    return f"{max(1, round(seconds / 60))} мин."


# ---------- ссылка «причина бана» ----------
def _sign(payload):
    key = hashlib.sha256(b"cloup-ban-link:" + core.BOT_TOKEN.encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()[:32]


def make_token(uid, at):
    payload = base64.urlsafe_b64encode(json.dumps({"u": str(uid), "a": int(at)}).encode()).decode().rstrip("=")
    return f"{payload}.{_sign(payload)}"


def parse_token(token):
    try:
        payload, signature = str(token).rsplit(".", 1)
        if not hmac.compare_digest(_sign(payload), signature):
            return None
        raw = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(raw["u"]), int(raw["a"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def page_url(uid, rec):
    return f"{PUBLIC_URL}/ban/{make_token(uid, rec['at'])}" if PUBLIC_URL else f"/ban/{make_token(uid, rec['at'])}"


def public(uid, rec):
    """Что можно показать самому человеку: срок и ссылка. Сама причина лежит только на странице по ссылке."""
    return {"id": str(uid), "forever": not rec["until"], "until": rec["until"], "until_text": date_text(rec["until"]) if rec["until"] else "",
            "left_text": left_text(rec["until"]), "url": page_url(uid, rec), "contact": DEVELOPER}


def status(uid):
    """Описание бана или None, если человек не забанен (истёкший бан снимается сам)."""
    rec = data["bans"].get(str(uid))
    if not rec:
        return None
    if rec["until"] and rec["until"] <= time.time():
        with lock:
            data["bans"].pop(str(uid), None)
            save()
        return None
    return public(uid, rec)


def ban_text(info):
    if info["forever"]:
        return "⛔ Вы заблокированы навсегда."
    return f"⛔ Вы заблокированы на {info['left_text']} (до {info['until_text']})."


def ban_markup(info):
    url = info["url"]
    return {"inline_keyboard": [[{"text": "Причина бана", "url": url}]]} if url.startswith("http") else None


def send_ban(chat_id, info):
    params = {"chat_id": chat_id, "text": ban_text(info) + "\nНейросеть заметила нарушение правил, администратор принял решение."}
    markup = ban_markup(info)
    if markup:
        params["reply_markup"] = markup
    try:
        tg("sendMessage", **params)
    except Exception as e:
        log.warning("Сообщение о бане не отправлено: %s", safe(e))


def enforce(chat_id, msg, group):
    """True, если автор сообщения забанен (владельца не трогаем). В личке ему отвечаем, в группе молчим."""
    user = msg.get("from", {})
    uid = user.get("id")
    if not uid or is_owner(user):
        return False
    info = status(uid)
    if not info:
        return False
    if not group and time.time() - notified.get(uid, 0) > 60:
        notified[uid] = time.time()
        send_ban(chat_id, info)
    return True


def ban(uid, days=0, forever=False, reason=""):
    """Банит человека. Возвращает описание бана."""
    now = int(time.time())
    if not forever and not 0 < int(days) <= 3650:
        raise core.BotError("Срок бана: от 1 до 3650 дней или навсегда.")
    with lock:
        account = None
        try:
            import billing
            account = billing.account(uid)
        except Exception:
            pass
        rec = {"until": 0 if forever else now + int(days) * 86400, "reason": (reason or "нарушение правил").strip()[:300],
               "at": now, "name": (account or {}).get("name", "")}
        data["bans"][str(uid)] = rec
        data["flags"] = [f for f in data["flags"] if f["uid"] != str(uid)]  # флаги этого человека разобраны
        save()
    info = public(uid, rec)
    send_ban(int(uid), info)
    return info


def unban(uid):
    with lock:
        if data["bans"].pop(str(uid), None) is None:
            raise core.BotError("Этот человек не забанен.")
        save()
    try:
        tg("sendMessage", chat_id=int(uid), text="✅ Блокировка снята. Можно пользоваться ботом.")
    except Exception as e:
        log.warning("Сообщение о разбане не отправлено: %s", safe(e))


# ---------- флаги нейросети ----------
def last_user_text(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content")
            return (content if isinstance(content, str) else " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)))[:240]
    return ""


def record_flag(uid, reason, excerpt):
    now = int(time.time())
    with lock:
        for f in reversed(data["flags"][-20:]):  # одно и то же сообщение дважды не считаем
            if f["uid"] == str(uid) and now - f["at"] < 30:
                return
        name = ""
        try:
            import billing
            name = billing.account(uid).get("name", "")
        except Exception:
            pass
        data["flags"].append({"uid": str(uid), "name": name, "at": now, "reason": reason, "text": excerpt})
        data["flags"] = data["flags"][-MAX_FLAGS:]
        data["counts"][str(uid)] = data["counts"].get(str(uid), 0) + 1
        recent = sum(1 for f in data["flags"] if f["uid"] == str(uid) and now - f["at"] < 86400)
        save()
    if recent == 3:
        try:
            import billing
            billing.notify_owners(f"⚠️ Нейросеть уже трижды за сутки отметила человека {name or uid} (ID {uid}). "
                                  "Решение за тобой: админка → «Бан».")
        except Exception:
            pass


def flag_hook(text, messages):
    """Нейросеть могла дописать служебную метку [[ФЛАГ: причина]]. Убираем её из ответа и записываем флаг."""
    found = list(MARK.finditer(text))
    if not found:
        return text
    reason = found[-1].group(1).strip()[:80] or "нарушение правил"
    cleaned = MARK.sub(" ", text).strip() or "Это я обсуждать не буду."
    try:
        import billing
        state = getattr(billing.ctx, "state", None)
        if state:
            record_flag(state["uid"], reason, last_user_text(messages))
    except Exception as e:
        log.warning("Флаг не записан: %s", safe(e))
    return cleaned


def dismiss_flag(uid, at):
    with lock:
        before = len(data["flags"])
        data["flags"] = [f for f in data["flags"] if not (f["uid"] == str(uid) and f["at"] == int(at))]
        if len(data["flags"]) == before:
            raise core.BotError("Такого флага уже нет.")
        save()


def admin_data():
    now = time.time()
    with lock:
        bans = [{"id": uid, "name": rec.get("name", ""), "reason": rec["reason"], "at": rec["at"], "until": rec["until"],
                 "forever": not rec["until"], "left_text": left_text(rec["until"])}
                for uid, rec in data["bans"].items() if not rec["until"] or rec["until"] > now]
        flags = [dict(f, count=data["counts"].get(f["uid"], 0)) for f in reversed(data["flags"])]
    bans.sort(key=lambda b: -b["at"])
    return {"bans": bans, "flags": flags[:100]}


def command(name, msg, argument):
    """/block ID дни|forever причина, /unblock ID, /blocks. Только владелец. Названия не /ban и /unban:
    эти команды уже заняты модерацией групп."""
    if name not in ("/block", "/unblock", "/blocks"):
        return None
    if not is_owner(msg.get("from", {})):
        return "Это только для владельца."
    parts = argument.split(maxsplit=2)
    if name == "/blocks":
        rows = admin_data()["bans"]
        return "\n".join(f"{b['id']} {b['name']} · {b['left_text']} · {b['reason']}" for b in rows) or "Банов нет."
    if name == "/unblock":
        if not parts or not parts[0].isdigit():
            return "Формат: /unblock ID"
        unban(parts[0])
        return f"Разбанил {parts[0]}."
    if len(parts) < 2 or not parts[0].isdigit():
        return "Формат: /block ID дни|forever причина"
    arg = parts[1].lower()
    reason = parts[2] if len(parts) > 2 else ""
    if arg in ("forever", "навсегда"):
        info = ban(parts[0], forever=True, reason=reason)
    elif arg.isdigit():
        info = ban(parts[0], days=int(arg), reason=reason)
    else:
        return "Формат: /block ID дни|forever причина"
    return f"Забанил {parts[0]}: {info['left_text']}."


# ---------- страница «причина бана» ----------
def _between(text, start, end):
    a = text.index(start) + len(start)
    return text[a:text.index(end, a)]


def page(token):
    """Страница с причиной бана в том же пиксельном стиле. Разметку и стили берём из app.html, чтобы они не расходились."""
    parsed = parse_token(token)
    if not parsed:
        return None
    uid, at = parsed
    rec = data["bans"].get(uid)
    if rec and rec["at"] == at and (not rec["until"] or rec["until"] > time.time()):
        info = dict(public(uid, rec), reason=rec["reason"])
        call = f"bugShow('reason', {json.dumps(info, ensure_ascii=False).replace('</', '<' + chr(92) + '/')});"
    else:
        call = "bugShow('unbanned', {});"
    try:
        with open(os.path.join(HERE, "app.html"), encoding="utf-8") as f:
            source = f.read()
        css = _between(source, "/*BUG-CSS-START*/", "/*BUG-CSS-END*/")
        block = _between(source, "<!--BUG-START-->", "<!--BUG-END-->")
    except (OSError, ValueError):
        return None
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>Cloup · бан</title><style>html,body{{margin:0;height:100%;background:#000}}{css}</style></head>'
            f'<body>{block}<script>{call}</script></body></html>')


core.flag_hook = flag_hook
load()
