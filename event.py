"""Ивент: владелец собирает его в админ-панели, а бот показывает всем: текст, кнопки-ссылки,
HTML-игру, опросы и тесты. Ссылки и игра открываются во встроенном окне Telegram (web-view)."""
import html
import json
import os
import re
import threading
import time

import features
from core import PUBLIC_URL, BotError, log, safe, state, state_lock, tg, update_chat

HERE = os.path.dirname(os.path.abspath(__file__))
# Как и moderation.json: на бесплатном Render файл стирается при деплое, подключи Disk и укажи EVENT_FILE=/data/event.json
EVENT_FILE = os.environ.get("EVENT_FILE", os.path.join(HERE, "event.json"))
HTML_LIMIT = 500 * 1024
MAX_BUTTONS, MAX_POLLS = 8, 12

lock = threading.RLock()
current = {}  # действующий ивент или {}


def load():
    try:
        with open(EVENT_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            current.update(data)
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Ивент не прочитан: %s", safe(e))


def save():
    try:
        tmp = EVENT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False)
        os.replace(tmp, EVENT_FILE)
    except Exception as e:
        log.warning("Ивент не сохранён в файл (останется до перезапуска): %s", safe(e))


def clean_url(url):
    url = str(url or "").strip()
    if not re.fullmatch(r"https?://[^\s<>\"']{3,500}", url, re.I):
        raise BotError(f"Ссылка должна начинаться с http:// или https://: {url[:60]}")
    return url


def normalize(raw, old=None):
    """Проверенный ивент из того, что прислала админка. Ошибка BotError с понятным текстом."""
    if not isinstance(raw, dict):
        raise BotError("Пустой ивент.")
    title = str(raw.get("title", "")).strip()[:100]
    text = str(raw.get("text", "")).strip()[:3000]
    if not title:
        raise BotError("Напиши название ивента.")
    buttons = []
    for item in (raw.get("buttons") or [])[:MAX_BUTTONS]:
        label = str((item or {}).get("text", "")).strip()[:40]
        url = str((item or {}).get("url", "")).strip()
        if not label and not url:
            continue
        buttons.append({"text": label or "Открыть", "url": clean_url(url)})
    page = raw.get("html")
    game = None
    if isinstance(page, dict) and page.get("keep") and old and old.get("html"):
        game = old["html"]
    elif isinstance(page, dict) and str(page.get("code", "")).strip():
        code = str(page["code"])
        if len(code.encode("utf-8")) > HTML_LIMIT:
            raise BotError("HTML-файл больше 500 КБ.")
        game = {"name": str(page.get("name") or "game.html")[:80], "code": code}
    polls = []
    for item in (raw.get("polls") or [])[:MAX_POLLS]:
        question = str((item or {}).get("q", "")).strip()
        options = [str(o).strip()[:100] for o in ((item or {}).get("options") or []) if str(o).strip()]
        if not question and not options:
            continue
        if not question or not 2 <= len(options) <= 10:
            raise BotError("В каждом вопросе нужен текст и от 2 до 10 вариантов ответа.")
        correct = item.get("correct")
        if correct in ("", None):
            correct = None
        elif isinstance(correct, int) and 0 <= correct < len(options):
            pass
        else:
            raise BotError(f"Неверный номер правильного ответа в вопросе «{question[:40]}».")
        polls.append({"q": question[:300], "options": options, "correct": correct,
                      "explain": str(item.get("explain", "")).strip()[:200]})
    if not (text or buttons or game or polls):
        raise BotError("Добавь хоть что-то: текст, кнопку, игру или вопрос.")
    return {"id": int(time.time() * 1000), "title": title, "text": text, "buttons": buttons,
            "game_label": str(raw.get("game_label") or "🎮 Играть").strip()[:40] or "🎮 Играть",
            "html": game, "polls": polls, "created": time.time()}


def set_event(raw):
    with lock:
        fresh = normalize(raw, dict(current))  # сначала проверка: при ошибке старый ивент остаётся
        current.clear()
        current.update(fresh)
        save()
        return meta()


def clear():
    with lock:
        current.clear()
        save()


def meta():
    """Описание ивента для админки: без кода игры."""
    with lock:
        if not current:
            return None
        game = current.get("html")
        return {"id": current["id"], "title": current["title"], "text": current["text"],
                "buttons": list(current["buttons"]), "game_label": current["game_label"],
                "html": {"name": game["name"], "size": len(game["code"].encode("utf-8"))} if game else None,
                "polls": [dict(p) for p in current["polls"]]}


def public():
    """Для обычных пользователей мини-приложения."""
    with lock:
        if not current:
            return None
        return {"id": current["id"], "title": current["title"], "text": current["text"],
                "buttons": list(current["buttons"]), "game_label": current["game_label"],
                "has_game": bool(current.get("html")), "polls": len(current["polls"])}


def game_code(event_id=None):
    with lock:
        game = current.get("html")
        if not game or (event_id is not None and str(current.get("id")) != str(event_id)):
            return None
        return game["code"]


def game_url():
    return f"{PUBLIC_URL}/event/game/{current['id']}"


def keyboard(private):
    """Кнопки под сообщением. В личке они открываются в окне Telegram (web_app), в группе — по ссылке."""
    def link(text, url):
        if private and url.lower().startswith("https://"):
            return {"text": text, "web_app": {"url": url}}
        return {"text": text, "url": url}

    rows = []
    if current.get("html"):
        rows.append([link(current["game_label"], game_url())])
    rows += [[link(b["text"], b["url"])] for b in current["buttons"]]
    if current["polls"]:
        quiz = any(p["correct"] is not None for p in current["polls"])
        label = ("📝 Пройти тест" if quiz else "📊 Ответить на опрос") + f" ({len(current['polls'])})"
        rows.append([{"text": label, "callback_data": f"ev:p:{current['id']}"}])
    return {"inline_keyboard": rows} if rows else None


def caption():
    text = f"🎁 <b>{html.escape(current['title'])}</b>"
    if current["text"]:
        text += "\n\n" + html.escape(current["text"])
    return text


def send_to(chat_id):
    """Показывает ивент в чате. Возвращает False, если ивента нет."""
    with lock:
        if not current:
            return False
        extra = {}
        markup = keyboard(int(chat_id) > 0)
        if markup:
            extra["reply_markup"] = markup
        tg("sendMessage", chat_id=chat_id, text=caption(), parse_mode="HTML",
           disable_web_page_preview=True, **extra)
        return True


def send_polls(chat_id, event_id=None):
    """Присылает опросы и вопросы теста по одному. Возвращает число отправленных."""
    with lock:
        if not current or (event_id is not None and str(current["id"]) != str(event_id)):
            raise BotError("Этот ивент уже обновился. Открой новый: /event")
        polls = [dict(p) for p in current["polls"]]
    for number, poll in enumerate(polls, 1):
        quiz = poll["correct"] is not None
        params = {"chat_id": chat_id, "question": poll["q"], "is_anonymous": int(chat_id) < 0,
                  "options": [{"text": o} for o in poll["options"]]}
        if quiz:
            params.update(type="quiz", correct_option_id=poll["correct"])
            if poll["explain"]:
                params["explanation"] = poll["explain"]
        tg("sendPoll", **params)
        time.sleep(0.3)
    return len(polls)


def broadcast():
    """Ивент всем, кто не отписался от новостей. (доставлено, ошибок) или None, если рассылка уже идёт."""
    if not features.broadcast_lock.acquire(blocking=False):
        return None
    try:
        with state_lock:
            targets = [int(i) for i, c in state["chats"].items() if c["news"]]
        ok = failed = 0
        for chat_id in targets:
            try:
                send_to(chat_id)
                ok += 1
            except Exception as e:
                failed += 1
                if "Forbidden" in str(e) or "chat not found" in str(e):
                    update_chat(chat_id, news=False)
            time.sleep(0.1)  # лимиты Telegram
        return ok, failed
    finally:
        features.broadcast_lock.release()


def on_callback(cq):
    """Кнопка «Пройти тест». True, если нажатие моё."""
    data = cq.get("data") or ""
    if not data.startswith("ev:"):
        return False

    def answer(text="", alert=False):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text, show_alert=alert)
        except Exception as e:
            log.warning("Ивент: ответ на кнопку: %s", safe(e))

    try:
        _, action, event_id = data.split(":", 2)
        user = cq["from"]["id"]
        if action == "p":
            answer("Присылаю вопросы…")
            try:
                send_polls(user, event_id)
            except BotError as e:
                answer(str(e), True)
            except Exception as e:
                log.warning("Ивент: опросы не отправлены: %s", safe(e))
                answer("Не могу написать тебе в личку. Открой диалог со мной, нажми /start и повтори.", True)
    except Exception as e:
        log.error("Ивент: кнопка: %s", safe(e))
        answer()
    return True


def command(chat_id, argument, owner, private):
    """/event: показать ивент. Владелец в личке: /event off — выключить."""
    if owner and private and argument.strip().lower() in ("off", "выкл", "стоп"):
        clear()
        return "Ивент выключен."
    if not send_to(chat_id):
        return "Сейчас ивентов нет. Загляни позже 🎈"
    if owner and private:
        return "Это текущий ивент. Менять и рассылать: /admin → Ивент. Выключить: /event off"
    return ""
