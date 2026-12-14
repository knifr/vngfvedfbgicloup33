"""Вход на сайт через виджет «Войти через Telegram» и подписанные сессии.
Сайт открывается по адресу /cloup.ai, домен нужно один раз указать в BotFather командой /setdomain."""
import base64
import hashlib
import hmac
import json
import time

from core import BOT_TOKEN

SESSION_DAYS = 30


def _sign(payload):
    key = hashlib.sha256(b"cloup-web-session:" + BOT_TOKEN.encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def check_widget(data):
    """Данные из виджета Telegram. Возвращает пользователя, если подпись верна и вход свежий."""
    try:
        fields = {k: str(v) for k, v in dict(data).items() if v not in (None, "")}
        received = fields.pop("hash")
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        if time.time() - int(fields["auth_date"]) > 86400:
            return None
        return {"id": int(fields["id"]), "first_name": fields.get("first_name", ""),
                "username": fields.get("username", "")}
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def make_session(user):
    payload = base64.urlsafe_b64encode(json.dumps(
        {"id": user["id"], "n": user.get("first_name", ""), "u": user.get("username", ""),
         "exp": int(time.time()) + SESSION_DAYS * 86400}, ensure_ascii=False).encode()).decode()
    return f"{payload}.{_sign(payload)}"


def check_session(token):
    """Возвращает пользователя по сессии с сайта или None."""
    try:
        payload, signature = str(token).rsplit(".", 1)
        if not hmac.compare_digest(_sign(payload), signature):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        if data["exp"] < time.time() or not isinstance(data["id"], int):
            return None
        return {"id": data["id"], "first_name": data.get("n", ""), "username": data.get("u", "")}
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
