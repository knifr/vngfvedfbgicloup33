"""Свои стикеры бота: кот-куб с эмоциями (папка stickers/).

В папке у каждого стикера два файла: name.webm (для Telegram, видеостикер) и name.webp (лёгкая
анимация для мини-приложения: WebM в мобильных WebView играет не везде).
Бот сам подбирает стикер по настроению разговора, отправляет по просьбе («пришли стикер грустно»)
и может создать из них стикерпак, который можно добавить себе (/stickerpack, только владелец)."""
import json
import os
import random
import re
import threading
import time

from core import log, safe, tg, tg_upload

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stickers")
# шанс приложить стикер к ответу бота: в личке и в приложении полный, в группе вдвое меньше (0 — выключить)
CHANCE = float(os.environ.get("STICKER_CHANCE", "0.25"))
COOLDOWN = 90  # не чаще раза в 1,5 минуты в одном чате, чтобы не спамить

# имя файла: (эмодзи, подпись на стикере, слова в сообщении)
CATALOG = {
    "privet": ("👋", "Привет!", r"привет|здаров|здравствуй|хай(?!\w)|добр(?:ое|ый) (?:утро|день|вечер)"),
    "lyublyu": ("😍", "Люблю", r"люблю|любов|влюб|сердечк|обожаю|любимый|милаш|милый|милая|зайка|солнышко|❤|😍|🥰|😘"),
    "myau": ("🐱", "Мяу!", r"мяу|котик|кошк|киса|мур(?!\w)|🐱|😺|😸"),
    "ahaha": ("😂", "Ахаха", r"ха-?ха|ахах|хах|лол|ор(?:у|нул)|ржу|смешно|угар|😂|🤣|😆"),
    "ogo": ("😮", "Ого!", r"ого(?!\w)|офигеть|охренеть|не может быть|вау|ничего себе|обалдеть|шок|🤯|😱|😮"),
    "grustno": ("😢", "Грустно", r"груст|тоскливо|печаль|обидно|не повезло|жалко|эх(?!\w)|😢|😞|☹"),
    "zlyus": ("😡", "Злюсь", r"злюсь|бесит|бесишь|достал|раздража|ненавижу|😡|😠|🤬"),
    "wink": ("😉", "Ну-ну", r"ну-?ну|ага,? конечно|шучу|подмигну|флиртуешь|хитр|😉|😏"),
    "splyu": ("😴", "Сплю", r"спокойной ночи|спокойной|доброй ночи|сладких снов|пойду спать|иду спать|хочу спать|сплю|😴|💤"),
    "dumayu": ("🤔", "Хмм...", r"хмм|думаю|не уверен|сомнева|интересно, что|🤔"),
    "plachu": ("😭", "Ууу...", r"плачу|рыдаю|сейчас заплачу|до слёз|до слез|😭"),
    "kruto": ("😎", "Круто!", r"круто|класс(?!\w)|огонь|супер|молодец|красавч|отлично|топ(?!\w)|🔥|😎|👍"),
    "spasibo": ("🙏", "Спасибо", r"спасибо|благодар|выручил|🙏"),
}
WORDS = {name: re.compile(item[2], re.I) for name, item in CATALOG.items()}
# порядок важен: первыми проверяются самые чёткие настроения
ORDER = ("splyu", "spasibo", "ahaha", "plachu", "zlyus", "lyublyu", "ogo", "kruto", "grustno", "wink", "dumayu", "myau",
         "privet")

# какой стикер ответить на присланный человеком (по его эмодзи)
BY_EMOJI = {}
for _name, _chars in {
    "ahaha": "😂🤣😆😹😄", "lyublyu": "❤️😍🥰😘💕💖💗", "grustno": "😢😞😔☹️🥺", "plachu": "😭",
    "zlyus": "😡😠🤬", "ogo": "😮😱🤯😲", "kruto": "😎👍🔥💪🤩🎉", "splyu": "😴💤🌙", "dumayu": "🤔🧐😐",
    "wink": "😉😏", "privet": "👋🤝", "spasibo": "🙏", "myau": "🐱😺😸😻",
}.items():
    for _char in _chars:
        BY_EMOJI[_char] = _name

ASK = re.compile(
    r"(?:пришли|отправь|кинь|скинь|покажи|дай|давай|хочу|хотел бы|можно|сделай|скажи)\s+(?:ещё\s+|еще\s+)?(?:мне\s+)?"
    r"(?:(?:свой|твой|какой[- ]нибудь|любой|один|случайный|новый)\s+)?стикер(?P<many>ы|пак\w*|ов)?(?P<rest>.*)$"
    r"|^\W*стикер(?P<many2>ы|пак\w*)?(?:\s+(?P<rest2>[^?]{0,40}))?\W*$"
    r"|(?:какие|список|все)\s+(?:у тебя\s+)?(?:есть\s+)?стикер\w*", re.I | re.S)

file_ids = {}   # name -> file_id в Telegram: после первой отправки файл заново грузить не нужно
pending = {}    # chat_id -> name: стикер, который отправится сразу после текстового ответа
last_sent = {}
lock = threading.Lock()


def exists(name):
    return name in CATALOG and os.path.exists(os.path.join(HERE, name + ".webm"))


def available():
    return [name for name in CATALOG if exists(name)]


def web(name):
    """Анимированный WebP для мини-приложения или None."""
    path = os.path.join(HERE, name + ".webp")
    if name in CATALOG and os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    return None


def list_text():
    names = available()
    if not names:
        return "Стикеров у меня пока нет."
    return ("Мои стикеры: " + ", ".join(f"{CATALOG[n][1].rstrip('!.')} {CATALOG[n][0]}" for n in names)
            + ".\nПопроси: «пришли стикер» или «пришли стикер грустно».")


def by_text(text):
    """Подходящий по смыслу стикер для текста или None."""
    text = text or ""
    for name in ORDER:
        if not exists(name):
            continue
        if name == "privet" and len(text) > 30:  # приветствие где-то в середине длинного сообщения не в счёт
            continue
        if WORDS[name].search(text):
            return name
    return None


def request(text):
    """Просят стикер: None, "list" (показать список), имя стикера или "random"."""
    found = ASK.search(text or "")
    if not found or not available():
        return None
    groups = found.groupdict()
    if groups.get("many") or groups.get("many2") or found.group(0).lower().lstrip().startswith(("какие", "список", "все")):
        return "list"
    rest = (groups.get("rest") or groups.get("rest2") or "").strip(" .,!")
    return by_text(rest) or "random"


def pick_random(chat_id=None):
    names = [n for n in available() if n != last_name.get(chat_id)]
    return random.choice(names or available())


last_name = {}


def _reply_params(reply_to):
    return {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}} if reply_to else {}


def send(chat_id, name, reply_to=None):
    """Отправляет стикер в Telegram. True, если получилось."""
    if not exists(name):
        return False
    try:
        cached = file_ids.get(name)
        if cached:
            try:
                tg("sendSticker", chat_id=chat_id, sticker=cached, **_reply_params(reply_to))
                last_name[chat_id] = name
                return True
            except RuntimeError as e:  # file_id мог устареть: отправим файл заново
                log.info("Стикер %s: %s", name, safe(e))
                file_ids.pop(name, None)
        with open(os.path.join(HERE, name + ".webm"), "rb") as f:
            data = f.read()
        form = {"chat_id": chat_id}
        if reply_to:
            form["reply_parameters"] = json.dumps(_reply_params(reply_to)["reply_parameters"])
        result = tg_upload("sendSticker", form, {"sticker": (name + ".webm", data, "video/webm")})
        file_ids[name] = (result.get("sticker") or {}).get("file_id")
        last_name[chat_id] = name
        return True
    except Exception as e:
        log.warning("Стикер %s не отправлен: %s", name, safe(e))
        return False


def answer_request(chat_id, wanted, reply_to=None):
    """Исполняет просьбу из request(). Возвращает текст для отправки или пустую строку."""
    if wanted == "list":
        return list_text()
    name = pick_random(chat_id) if wanted == "random" else wanted
    if send(chat_id, name, reply_to):
        return ""
    return "Не получилось отправить стикер, попробуй ещё раз."


# --- сами подбираем стикер к ответу -----------------------------------------------------------
def choose(user_text, reply, user_emoji=None):
    """Какой стикер подходит к разговору, или None. Сначала настроение человека, потом ответа."""
    if user_emoji:
        name = BY_EMOJI.get(user_emoji) or BY_EMOJI.get((user_emoji or "")[:1])
        if name and exists(name):
            return name
    if len(reply or "") > 400 or "```" in (reply or ""):  # длинный или технический ответ без стикера
        return None
    return by_text(user_text) or by_text(reply)


def allowed(key, group, user_sticker=False):
    """Бросаем кубик и проверяем паузу."""
    if CHANCE <= 0:
        return False
    chance = 0.6 if user_sticker else CHANCE * (0.5 if group else 1)
    with lock:
        if time.time() - last_sent.get(key, 0) < COOLDOWN or random.random() > min(chance, 1):
            return False
        last_sent[key] = time.time()
    return True


def plan(chat_id, user_text, reply, user_emoji=None, group=False, serious=False):
    """Решает, прикладывать ли стикер к ответу. Отправится в flush() после текста."""
    if serious:  # поддержка, горе, кризис: стикеры неуместны
        return
    name = choose(user_text, reply, user_emoji)
    if name and allowed(chat_id, group, bool(user_emoji)):
        pending[chat_id] = name


def flush(chat_id, reply_to=None):
    name = pending.pop(chat_id, None)
    if name:
        send(chat_id, name, reply_to)


def for_app(chat_id, user_text, reply, serious=False):
    """Для мини-приложения: имя стикера или None."""
    if serious:
        return None
    name = choose(user_text, reply)
    return name if name and allowed(("app", chat_id), False) else None


# --- стикерпак -------------------------------------------------------------------------------
def make_pack(owner_id, bot_username):
    """Создаёт набор стикеров из этих файлов от имени владельца. Возвращает текст для чата."""
    names = available()
    if not names:
        return "Папка stickers пуста."
    if not bot_username:
        return "Не знаю имя бота, попробуй ещё раз через минуту."
    pack = f"cloupcat_by_{bot_username}".lower()
    try:
        tg("getStickerSet", name=pack)
        return f"Набор уже есть: https://t.me/addstickers/{pack}"
    except RuntimeError:
        pass  # набора нет, создаём
    items, files = [], {}
    for i, name in enumerate(names):
        with open(os.path.join(HERE, name + ".webm"), "rb") as f:
            files[f"s{i}"] = (name + ".webm", f.read(), "video/webm")
        items.append({"sticker": f"attach://s{i}", "format": "video", "emoji_list": [CATALOG[name][0]]})
    try:
        tg_upload("createNewStickerSet", {"user_id": owner_id, "name": pack, "title": "Куб Cloup",
                                          "stickers": json.dumps(items)}, files, timeout=120)
    except RuntimeError as e:
        return f"Telegram не создал набор: {e}"
    return f"Готово, набор создан: https://t.me/addstickers/{pack}\nДобавь его себе, и стикеры будут и у тебя."
