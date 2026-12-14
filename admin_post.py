"""Отправка от владельца из админки: текст, фото, стикер, опрос, реклама с кнопкой-ссылкой.
Можно слать себе на проверку, в один чат или рассылкой (все / только группы / только личка)."""
import html
import io
import json
import re
import time

import features
import stickers
from core import BotError, log, safe, state, state_lock, tg, tg_upload, update_chat

CAPTION_LIMIT = 1000
TEXT_LIMIT = 3500
AUDIENCES = {"all": "всем", "groups": "группам", "private": "личкам"}
URL = re.compile(r"^https?://\S+$", re.I)


def parse(body):
    """Проверяет то, что прислала админка, и возвращает готовое описание поста."""
    text = str(body.get("text", "")).strip()[:TEXT_LIMIT]
    post = {"text": text, "ad": bool(body.get("ad")), "pin": bool(body.get("pin")), "photo": None,
            "sticker": None, "poll": None, "button": None}
    button_text, button_url = str(body.get("button_text", "")).strip()[:60], str(body.get("button_url", "")).strip()
    if button_text or button_url:
        if not button_text or not URL.match(button_url) or len(button_url) > 500:
            raise BotError("Кнопка: нужны подпись и ссылка, начинающаяся с https://")
        post["button"] = {"text": button_text, "url": button_url}
    name = str(body.get("sticker", "")).strip()
    if name:
        if not stickers.exists(name):
            raise BotError("Такого стикера нет.")
        post["sticker"] = name
    poll = body.get("poll")
    if isinstance(poll, dict) and str(poll.get("q", "")).strip():
        options = [str(o).strip()[:100] for o in (poll.get("options") or []) if str(o).strip()][:10]
        if len(options) < 2:
            raise BotError("В опросе нужно минимум два варианта ответа.")
        correct = poll.get("correct")
        if correct in ("", None):
            correct = None
        else:
            try:
                correct = int(correct) - 1
            except (TypeError, ValueError):
                raise BotError("Номер правильного ответа должен быть числом.")
            if not 0 <= correct < len(options):
                raise BotError("Номера правильного ответа нет среди вариантов.")
        post["poll"] = {"q": str(poll["q"]).strip()[:300], "options": options, "correct": correct,
                        "anonymous": bool(poll.get("anonymous", True))}
    return post


def label(post):
    """Текст с пометкой «Реклама», если она включена."""
    text = post["text"]
    if post["ad"]:
        text = "<i>Реклама</i>" + ("\n\n" + text if text else "")
    return text


def _markup(post):
    if not post["button"]:
        return {}
    return {"reply_markup": {"inline_keyboard": [[{"text": post["button"]["text"], "url": post["button"]["url"]}]]}}


def _text(chat_id, text, **extra):
    """Сначала как HTML (жирный, ссылки), а если разметка кривая — обычным текстом."""
    try:
        return tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True, **extra)
    except RuntimeError as e:
        if "parse entities" not in str(e):
            raise
        return tg("sendMessage", chat_id=chat_id, text=html.unescape(re.sub(r"</?[^>]+>", "", text)),
                  disable_web_page_preview=True, **extra)


def _photo(chat_id, photo, caption, **extra):
    data = {"chat_id": chat_id, **extra}
    if caption:
        data.update(caption=caption, parse_mode="HTML")
    files = {"photo": ("photo.jpg", io.BytesIO(photo), "image/jpeg")}
    try:
        return tg_upload("sendPhoto", _form(data), files)
    except RuntimeError as e:
        if not caption or "parse entities" not in str(e):
            raise
        data.pop("parse_mode")
        data["caption"] = html.unescape(re.sub(r"</?[^>]+>", "", caption))
        files = {"photo": ("photo.jpg", io.BytesIO(photo), "image/jpeg")}
        return tg_upload("sendPhoto", _form(data), files)


def _form(data):
    """Для загрузки файла Telegram ждёт вложенные поля строкой JSON."""
    return {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v).lower() if isinstance(v, bool) else v)
            for k, v in data.items()}


def send_post(chat_id, post):
    """Отправляет пост в один чат. Возвращает число отправленных сообщений."""
    sent, main = 0, None
    text = label(post)
    extra = _markup(post)
    if post["photo"]:
        if text and len(text) <= CAPTION_LIMIT:
            main = _photo(chat_id, post["photo"], text, **extra)
        else:
            main = _photo(chat_id, post["photo"], "")
            sent += 1
            if text:
                main = _text(chat_id, text, **extra)
        sent += 1
    elif text:
        main = _text(chat_id, text, **extra)
        sent += 1
    if post["sticker"]:
        if not stickers.send(chat_id, post["sticker"]):
            raise BotError("Стикер не отправился.")
        sent += 1
    if post["poll"]:
        poll = post["poll"]
        params = {"chat_id": chat_id, "question": poll["q"], "options": [{"text": o} for o in poll["options"]],
                  "is_anonymous": poll["anonymous"]}
        if poll["correct"] is not None:
            params.update(type="quiz", correct_option_id=poll["correct"], is_anonymous=poll["anonymous"])
        tg("sendPoll", **params)
        sent += 1
    if post["pin"] and main:
        try:
            tg("pinChatMessage", chat_id=chat_id, message_id=main["message_id"], disable_notification=True)
        except Exception as e:  # у бота может не быть права закреплять
            log.info("Закрепить не вышло: %s", safe(e))
    return sent


def audience(kind):
    """Кто получит рассылку. Отписавшиеся от новостей (/stop) не получают, это важно для рекламы."""
    with state_lock:
        chats = [(int(i), c) for i, c in state["chats"].items() if c["news"]]
    if kind == "groups":
        return [i for i, _ in chats if i < 0]
    if kind == "private":
        return [i for i, _ in chats if i > 0]
    return [i for i, _ in chats]


def broadcast(post, kind):
    """(доставлено, ошибок) или None, если другая рассылка уже идёт."""
    if not features.broadcast_lock.acquire(blocking=False):
        return None
    try:
        ok = failed = 0
        for chat_id in audience(kind):
            try:
                send_post(chat_id, post)
                ok += 1
            except Exception as e:
                failed += 1
                log.info("Отправка в %s: %s", chat_id, safe(e))
                if "Forbidden" in str(e) or "chat not found" in str(e):
                    update_chat(chat_id, news=False)
            time.sleep(0.3)  # лимиты Telegram
        return ok, failed
    finally:
        features.broadcast_lock.release()
