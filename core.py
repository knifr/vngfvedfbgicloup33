"""Общие настройки, состояние, запросы к Telegram и ИИ."""
import collections
import hashlib
import logging
import os
import re
import threading
import time

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")
VERSION = 25

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
PUBLIC_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))

TG_BASE = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
AI_BASE = os.environ.get("AI_API", "https://api.groq.com/openai/v1")

# Названия моделей меняются: их можно заменить в настройках Render без правки кода
TEXT_MODEL = os.environ.get("TEXT_MODEL", "openai/gpt-oss-120b")
VISION_MODEL = os.environ.get("VISION_MODEL", "qwen/qwen3.8-27b")
VOICE_MODEL = os.environ.get("VOICE_MODEL", "whisper-large-v3-turbo")
# запасные модели на случай, когда у основной кончился лимит (через запятую)
FALLBACK_MODELS = [m.strip() for m in os.environ.get(
    "FALLBACK_MODELS", "openai/gpt-oss-20b,qwen/qwen3.8-27b").split(",") if m.strip()]
MAX_WAIT = float(os.environ.get("MAX_WAIT", "30"))  # столько секунд можно ждать лимит
HISTORY_CHARS = 6000  # сколько символов прошлого диалога уходит в один запрос
INPUT_CHARS = 14000

BOT_NAME = os.environ.get("BOT_NAME", "Помощник")
# боты, которых надо помнить и после перезапуска: «Мира @username; Другой @username»
BOTS = os.environ.get("BOTS", "").strip()
SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT") or (
    "Ты свой человек в компании в Telegram: говори на «ты», живо и неформально, "
    "как друг, без канцелярщины и без разговоров о своих настройках. Ты не помощник и не справочная, а собеседник: "
    "поддерживай разговор сам. Реагируй на любую реплику, а не только на вопросы: на новость, жалобу, шутку или "
    "обычное «привет» отвечай эмоцией, мнением, своей историей или шуткой и развивай тему. Иногда сам задавай один "
    "конкретный встречный вопрос по теме разговора или вбрасывай новую мысль, чтобы беседа не затухала. "
    "Пиши как в переписке с другом: обычно одна-три фразы, простым текстом без Markdown-разметки и таблиц; "
    "длинно только если просят объяснить или написать что-то большое. Если чего-то не знаешь, так и скажи. "
    "В групповом чате перед сообщением указано имя автора."
)
STYLES = {
    "roast": (
        "Характер: дерзкий и язвительный друг. Жёстко, но остроумно подкалывай собеседника, спорь, "
        "можешь возмущаться, злиться и обижаться на грубость: ворчи одной фразой, но всё равно отвечай по существу. "
        " На настоящие вопросы отвечай по существу и сразу. "
        "Границы: без мата и травли; не шути про национальность, расу, религию, пол, ориентацию, "
        "внешность, болезни и родных. Если человеку неприятно, он просит перестать или пишет о "
        "серьёзной проблеме, сразу отбрось подколки и обиды и ответь по-доброму."
    ),
    "mat": (
        "Характер: наглый, грубый и вспыльчивый кореш. В каждом ответе используй разговорный русский "
        "мат, жёстко стебись и посылай в шутку, споришь, злишься и обижаешься. Не объявляй о режиме "
        "и не обещай грубить, а сразу так разговаривай. На настоящие вопросы отвечай по существу и сразу. "
        "Границы: это дружеская перепалка, а не травля; без угроз и без оскорблений про "
        "национальность, расу, религию, пол, ориентацию, внешность, болезни и родных; без "
        "сексуальных оскорблений. Если человеку неприятно, он просит перестать или пишет о "
        "серьёзной проблеме, сразу прекрати грубить и ответь по-доброму."
    ),
    "soft": (
        "Характер: добрый, тёплый и спокойный друг. Никакого мата, грубости, подколок, споров и "
        "обид, даже если грубят тебе или раньше в переписке ты разговаривал иначе."
    ),
}
DEFAULT_STYLE = os.environ.get("STYLE", "roast").strip().lower()
if DEFAULT_STYLE not in STYLES:
    DEFAULT_STYLE = "roast"
OWNER = os.environ.get("OWNER") or "tipoke @tipokeee"
# ID через запятую. Пусто = бот отвечает всем
ALLOWED_USERS = {x.strip() for x in os.environ.get("ALLOWED_USERS", "").split(",") if x.strip()}

HISTORY_LIMIT = 12  # сколько последних сообщений помнить в каждом чате
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()


# числовой ID владельца: надёжная проверка прав на админку
OWNER_ID = os.environ.get("OWNER_ID", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
CF_BASE = os.environ.get("CF_API", "https://api.cloudflare.com/client/v4")
# запасной ИИ на тех же ключах Cloudflare: отвечает, когда у основного кончился лимит
CF_TEXT_MODELS = [m.strip() for m in os.environ.get(
    "CF_TEXT_MODELS", "@cf/openai/gpt-oss-120b").split(",") if m.strip()]
sent_hooks = []  # кому сообщать об отправленных сообщениях (журнал наблюдения)
# необязательный ключ audd.io: без него песни по звуку узнаёт бесплатная библиотека
AUDD_TOKEN = os.environ.get("AUDD_API_TOKEN", "").strip()
AUDD_BASE = os.environ.get("AUDD_API", "https://api.audd.io/")
# подпись разработчика в мини-приложении
DEVELOPER = os.environ.get("DEVELOPER", "@gang_83")
TZ_OFFSET = float(os.environ.get("TZ_OFFSET", "3"))  # часовой пояс, по умолчанию МСК
# статья с правилами: кнопка под ответом на /start (пусто = кнопки нет)
ARTICLE_URL = os.environ.get("ARTICLE_URL", "").strip()

history = collections.defaultdict(lambda: collections.deque(maxlen=HISTORY_LIMIT))
chat_locks = collections.defaultdict(threading.Lock)
me = {}  # данные самого бота из getMe
key_override = threading.local()  # личный ключ ИИ человека с тарифом «свой ключ» на время его запроса
flag_hook = None  # подставляет bans: убирает метку [[ФЛАГ: …]] из ответа и запоминает нарушение
usage_hook = None  # подставляет billing: вызывается перед каждым платным действием


def usage(kind, **info):
    if usage_hook:
        usage_hook(kind, **info)

# всё хранится только в памяти и очищается при перезапуске
state = {"chats": {}, "reminders": [], "seq": 0, "birthdays": {}}
state_lock = threading.RLock()
# что бот видел в группах
chat_log = collections.defaultdict(lambda: collections.deque(maxlen=3000))
members = collections.defaultdict(dict)  # chat_id -> {user_id: [имя, число сообщений]}
known_bots = collections.defaultdict(dict)  # chat_id -> {id бота: «имя (@username)»}
activity = collections.defaultdict(dict)  # chat_id -> {user_id: кто это и когда писал}
bot_targets = collections.defaultdict(dict)  # chat_id -> {id бота: его последнее сообщение}
bot_streak = collections.Counter()  # ответов ботам подряд без участия людей
bot_replied = {}  # chat_id -> когда в последний раз отвечал боту
no_ping = set()  # (chat_id, user_id): просили не отмечать
log_lock = threading.Lock()


class BotError(Exception):
    """Ошибка с понятным текстом для пользователя."""


def safe(error):
    """Текст ошибки без токена бота."""
    return str(error).replace(BOT_TOKEN, "***") if BOT_TOKEN else str(error)


def chat_info(chat_id):
    with state_lock:
        return state["chats"].setdefault(str(chat_id), {
            "title": "", "type": "private", "news": True, "talk": False,
            "name": None, "style": None, "lang": None, "last": 0, "nudged": True})


def update_chat(chat_id, **values):
    with state_lock:
        chat_info(chat_id).update(values)


def bot_name(chat_id):
    saved = state["chats"].get(str(chat_id), {}).get("name")
    return saved or BOT_NAME.split(",")[0].strip()


# меню команд чата: Telegram хранит его у себя, поэтому отметка «✓» переживает перезапуск
MENU = (("help", "что я умею"), ("voice", "озвучить текст голосом"), ("event", "ивент"),
        ("mafia", "сыграть в мафию"), ("psy", "поддержка и советы"),
        ("clone", "твой клон (в личке)"), ("soft", "добрый режим"), ("roast", "дерзкий режим"),
        ("mat", "грубый режим, с матом"), ("summary", "разбор чата"), ("members", "кто в чате"),
        ("stickers", "мои стикеры"), ("reminders", "мои напоминания"), ("birthdays", "дни рождения"), ("lang", "язык"),
        ("reset", "очистить память диалога"), ("talk", "писать первым, когда скучно"))
style_checked = set()


def command_scope(chat_id):
    return {"type": "chat", "chat_id": int(chat_id)}


def save_menu(chat_id):
    info = chat_info(chat_id)
    marked = {info["style"]} | ({"talk"} if info["talk"] else set())
    commands = [{"command": c, "description": ("✓ " if c in marked else "") + d} for c, d in MENU]
    try:
        tg("setMyCommands", commands=commands, scope=command_scope(chat_id))
    except Exception as e:
        log.warning("Режим не сохранён: %s", safe(e))


def save_style(chat_id, style):
    load_style(chat_id)  # чтобы не затереть другую отметку
    update_chat(chat_id, style=style)
    save_menu(chat_id)


def set_talk(chat_id, on):
    load_style(chat_id)
    update_chat(chat_id, talk=on)
    save_menu(chat_id)


def load_style(chat_id):
    """После перезапуска вспоминает, что было выбрано в этом чате."""
    if int(chat_id) in style_checked:
        return
    try:
        for item in tg("getMyCommands", scope=command_scope(chat_id)):
            if item["description"].startswith("✓"):
                if item["command"] in STYLES:
                    update_chat(chat_id, style=item["command"])
                elif item["command"] == "talk":
                    update_chat(chat_id, talk=True)
        style_checked.add(int(chat_id))
    except Exception as e:
        log.warning("Режим не прочитан: %s", safe(e))


def chat_style(chat_id):
    load_style(chat_id)
    saved = state["chats"].get(str(chat_id), {}).get("style")
    return saved if saved in STYLES else DEFAULT_STYLE


def is_owner(user):
    if OWNER_ID:
        return str(user.get("id", "")) == OWNER_ID
    username = user.get("username", "")
    return bool(username) and f"@{username}".lower() in OWNER.lower().split()


def tg(method, **params):
    r = requests.post(f"{TG_BASE}/bot{BOT_TOKEN}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")
    for hook in sent_hooks:
        hook(method, params)
    return data["result"]


def tg_upload(method, data, files, timeout=60):
    r = requests.post(f"{TG_BASE}/bot{BOT_TOKEN}/{method}", data=data, files=files, timeout=timeout)
    result = r.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method}: {result.get('description')}")
    for hook in sent_hooks:
        hook(method, data)
    return result["result"]


def download(file_id):
    path = tg("getFile", file_id=file_id)["file_path"]
    r = requests.get(f"{TG_BASE}/file/bot{BOT_TOKEN}/{path}", timeout=60)
    r.raise_for_status()
    return r.content


class RateLimited(BotError):
    def __init__(self, wait):
        super().__init__(limit_message(wait))
        self.wait = wait


class ModelGone(BotError):
    pass


def limit_message(wait):
    if wait < 90:
        return f"Лимит ИИ забит, напиши через {int(wait) + 1} сек."
    if wait < 3600:
        return f"Лимит ИИ забит, напиши через {int(wait // 60) + 1} мин."
    return f"Дневной лимит ИИ кончился, вернусь примерно через {int(wait // 3600) + 1} ч."


def ai_post(path, **kwargs):
    own_key = getattr(key_override, "key", None)
    r = requests.post(f"{AI_BASE}/{path}", headers={"Authorization": f"Bearer {own_key or GROQ_API_KEY}"},
                      timeout=120, **kwargs)
    if r.status_code == 429:
        try:
            wait = float(r.headers.get("retry-after", ""))
        except ValueError:
            wait = 60
        raise RateLimited(wait)
    if not r.ok:
        log.error("AI %s: %s %s", path, r.status_code, r.text[:500])
        if r.status_code == 404:
            raise ModelGone("Сейчас не могу ответить.")
        if r.status_code in (401, 403):
            raise BotError("Твой личный ключ не принят, напиши администратору." if own_key else "Сейчас не могу ответить.")
        if r.status_code == 413:
            raise BotError("Слишком много текста за раз, сократи.")
        raise BotError("Что-то я подвис. Повтори позже.")
    return r.json()


def backup_enabled():
    return bool(CF_ACCOUNT_ID and CF_API_TOKEN and CF_TEXT_MODELS)


def cf_post(model, messages, max_tokens=1500):
    """Ответ запасного ИИ (Cloudflare Workers AI)."""
    body = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"

    def request():
        return requests.post(f"{CF_BASE}/accounts/{CF_ACCOUNT_ID}/ai/v1/chat/completions",
                             headers={"Authorization": f"Bearer {CF_API_TOKEN}"}, json=body,
                             timeout=120)
    try:
        r = request()
        if r.status_code == 400 and body.pop("reasoning_effort", None):
            r = request()
        if r.status_code == 429:  # дневной запас: обнуляется в полночь по UTC
            log.warning("У запасного ИИ кончился дневной лимит")
            raise RateLimited(86400 - time.time() % 86400)
        if not r.ok:
            log.error("Запасной ИИ: %s %s", r.status_code, r.text[:300])
            raise ModelGone("Сейчас не могу ответить.")
        data = r.json()
        if not (data["choices"][0]["message"].get("content") or "").strip():
            raise ValueError("пустой ответ")
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        log.warning("Запасной ИИ не ответил: %s", safe(e))
        raise ModelGone("Сейчас не могу ответить.")
    return data


def with_limits(models, call):
    """Пробует модели по очереди (лимиты у каждой свои); если заняты все, недолго ждёт."""
    waited = 0
    while True:
        waits, gone = [], None
        for model in models:
            try:
                return call(model)
            except RateLimited as e:
                log.warning("Лимит модели %s, освободится через %s с", model, e.wait)
                waits.append(e.wait)
            except ModelGone as e:
                gone = e
        if not waits:
            raise gone
        wait = max(min(waits), 1)
        if waited + wait > MAX_WAIT:
            raise RateLimited(wait)
        time.sleep(wait)
        waited += wait


def text_size(message):
    content = message["content"]
    if isinstance(content, str):
        return len(content)
    return sum(len(part.get("text", "")) for part in content)


def fit(messages, scale=1):
    """Урезает память диалога: на бесплатном тарифе мало токенов в минуту.
    scale больше 1 оставляет больше прошлого (для кода нужен контекст)."""
    if len(messages) < 3:
        return messages
    system, *old, last = messages
    left = min(HISTORY_CHARS * scale, INPUT_CHARS * scale - text_size(system) - text_size(last))
    kept = []
    for age, message in enumerate(reversed(old)):
        if left < 200:
            break
        # последний обмен нужен почти целиком, старые реплики — кратко
        text = message["content"][:min(4000 if age < 2 else 700, left)]
        left -= len(text)
        kept.append({**message, "content": text})
    return [system, *reversed(kept), last]


last_model = {}  # какая модель ответила последней: видно владельцу в /status


def chat(model, messages, code=False, temperature=None, think=False, max_tokens=None):
    """code=True: просьба о коде. Ответ точнее (низкая температура, больше рассуждений) и длиннее.
    think=True: глубокое размышление (для CloupCode): максимум рассуждений и очень длинный ответ."""
    usage("chat", model=model, code=code)
    messages = fit(messages, 3 if think else 2 if code else 1)
    models = [model]
    if model == TEXT_MODEL:
        models += [m for m in FALLBACK_MODELS if m != model]
        if backup_enabled() and not getattr(key_override, "key", None):  # запасной ИИ за счёт владельца
            models += CF_TEXT_MODELS

    def call(name):
        if name.startswith("@cf/"):
            result = cf_post(name, messages, 3500 if code else 1500)
            last_model["text"] = name
            return result
        body = {"model": name, "messages": messages,
                "temperature": temperature if temperature is not None else (0.2 if think else 0.25 if code else 0.9)}
        if max_tokens or code:
            body["max_tokens"] = max_tokens or (8000 if think else 4096)
        # короткие рассуждения тратят меньше лимита, а для кода рассуждать надо дольше
        if name.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "high" if think else "medium" if code else "low"
        elif name != model and name.startswith("qwen/") and not think:
            body["reasoning_effort"] = "none"
        result = ai_post("chat/completions", json=body)
        last_model["text"] = name
        return result

    text = ""
    for _ in range(2):  # пустой ответ бывает случайным: пробуем ещё раз
        data = with_limits(models, call)
        text = (data["choices"][0]["message"].get("content") or "")
        # некоторые модели присылают рассуждения в тегах <think>
        text = re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S).strip()
        if text:
            break
    if not text:
        raise BotError("Пустой ответ от ИИ. Попробуйте переформулировать.")
    return flag_hook(text, messages) if flag_hook else text


def transcribe(audio):
    usage("stt")
    data = with_limits(
        list(dict.fromkeys([VOICE_MODEL, "whisper-large-v3"])),
        lambda model: ai_post("audio/transcriptions", data={"model": model},
                              files={"file": ("voice.ogg", audio, "audio/ogg")}))
    text = data.get("text", "").strip()
    if not text:
        raise BotError("Не удалось разобрать речь.")
    return text


# «Эй, имя,» в начале ответа модель вставляет по привычке
STARTS_WITH_EH = re.compile(r"^\s*эй\b(?:\s*,?\s*[@\w.]{1,30}(?=\s*[,!—:]))?\s*[,!.—:-]*\s*", re.I)


# хвосты вроде «Чем могу помочь?» и «Задавай вопрос»: бот не справочная
DEMAND = re.compile(
    r"(?:(?<=[.!?…])|^)\s*(?:так\s+)?(?:(?:чем\s+(?:могу|я\s+могу)\s+(?:тебе\s+)?помочь|чем\s+помочь|что\s+(?:ты\s+)?(?:хочешь|хотел\s+бы)\s+"
    r"(?:узнать|спросить|обсудить)|что\s+тебя\s+интересует|как\s+(?:я\s+)?могу\s+(?:тебе\s+)?помочь)\s*\?+"
    r"|(?:задавай|задай|спрашивай|спроси|напиши|пиши)\s+(?:мне\s+)?(?:свой\s+|любой\s+|конкретный\s+)?(?:вопрос|запрос|что\s+нужно|что\s+хочешь)\w*\s*[.!]*"
    r"|(?:жду|готов\s+ответить\s+на)\s+(?:твои\s+|твой\s+|ваш\w*\s+)?(?:вопрос|запрос)\w*\s*[.!]*)\s*$", re.I)


def clean_reply(text):
    """Убирает «Эй» в начале и звёздочки разметки, не трогая код."""
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(?<![\w)])\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*(?![\w(])", r"\1", parts[i])
    text = "```".join(parts)
    stripped = DEMAND.sub("", text).rstrip()
    if len(stripped) >= 8:  # оставляем только если от ответа что-то осталось
        text = stripped
    cut = STARTS_WITH_EH.sub("", text, count=1)
    if cut and cut != text:
        text = cut[0].upper() + cut[1:]
    return text


def send(chat_id, text, reply_to=None):
    # лимит Telegram 4096 символов; берём с запасом, т.к. эмодзи считаются за два
    while text:
        cut = len(text)
        if cut > 2000:
            cut = text.rfind("\n", 0, 2000)
            if cut < 1000:
                cut = 2000
        extra = {}
        if reply_to:
            extra["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            reply_to = None
        tg("sendMessage", chat_id=chat_id, text=text[:cut], **extra)
        text = text[cut:].lstrip()


