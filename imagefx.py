"""Обработка фото: фильтры, обрезка по форме, размер. Перенесено из веб-чата Gotik AI (index.html).

Фразы: «пиксельный 50%», «закатный 75%», «черно-белый», «розовый», «теневой»,
«квадрат», «круг», «треугольник», «сердце», «размер 300x300». Можно вместе:
«пиксельный 50% квадрат», «размер 800x600 круг». Порядок как в оригинале:
размер → форма → фильтр.
"""
import html
import io
import json
import math
import re
import threading
import time
from collections import OrderedDict

from PIL import Image, ImageChops, ImageDraw, ImageOps, UnidentifiedImageError

from core import BotError, bot_name, download, tg, tg_upload

Image.MAX_IMAGE_PIXELS = 60_000_000

LAST_IMAGE_TTL = 2 * 3600       # «последняя картинка» в личке помнится 2 часа
MIN_SIDE, MAX_SIDE = 10, 2000   # границы размера, как в оригинале
DEFAULT_PERCENT = 50
MAX_FILE = 20 * 1024 * 1024

# (код, название, шаблон) — первое совпавшее выигрывает, как в оригинале
FILTERS = (
    ("pixel", "пиксельный", r"пиксел\w*|pixel\w*"),
    ("sunset", "закатный", r"закат\w*|sunset"),
    ("bw", "черно-белый", r"ч[её]рно[\s-]?бел\w*|ч[её]рный\s+белый|(?<!\w)ч/б(?!\w)|(?<!\w)чб(?!\w)"),
    ("pink", "розовый", r"розов\w*"),
    ("shadow", "теневой", r"тенев\w*|(?<!\w)тень(?!\w)"),
)
SHAPES = (
    ("square", "квадрат", r"квадрат\w*"),
    ("circle", "круг", r"(?<!\w)круг(?!\w)|(?<!\w)кругл\w*|(?<!\w)круж\w*"),
    ("triangle", "треугольник", r"треугольн\w*"),
    ("heart", "сердце", r"сердц\w*|сердеч\w*"),
)
FILTER_RE = [(c, n, re.compile(p, re.I)) for c, n, p in FILTERS]
SHAPE_RE = [(c, n, re.compile(p, re.I)) for c, n, p in SHAPES]
PERCENT_RE = re.compile(r"(\d{1,3})\s*%")
SIZE_RE = re.compile(r"(?:размер\w*\s+)?(\d+)\s*[xх×]\s*(\d+)", re.I)
SIZE_WORD = re.compile(r"размер\w*", re.I)
WORD = re.compile(r"[a-zа-яё0-9]+", re.I)
OTHER_REQUEST = re.compile(r"\s*(?:\S+[\s,]+)?(?:найди|найти|нарисуй|напомни)", re.I)  # это другие умения бота
WANTS_HELP = re.compile(r"фильтр|обработ|обрез|размер", re.I)

# слова, которые не считаются «лишним текстом» в просьбе
STOP = set("""и а в на по с со же ну ка бы еще ещё теперь только вот это эту этот сделай сделайте пожалуйста плиз плз
давай можешь можно примени применить наложи наложить добавь добавить фильтр фильтром фильтры эффект обрежь обрезать
обрезка обрезку форма форму формой формы размер размером фото картинка картинку картинке изображение изображения
снимок мне мой моё мою клоп до в виде сделать надо нужно нужен""".split())

HINT = ("Напиши, что сделать с фото. Примеры:\n"
        "• «пиксельный 50%» (только фильтр)\n"
        "• «квадрат» (только обрезка)\n"
        "• «размер 300x300» (только размер)\n"
        "• «пиксельный 50% квадрат» (комбинация)\n"
        "Фильтры: пиксельный, закатный, черно-белый, розовый, теневой. "
        "Формы: квадрат, круг, треугольник, сердце.")

last_image = OrderedDict()      # chat_id -> {"file_id", "time"}  (Telegram)
last_app = OrderedDict()        # user_id -> {"data", "time"}      (мини-приложение)
lock = threading.Lock()


# =====================  РАЗБОР ФРАЗЫ  =====================

def parse(text):
    """Словарь с просьбой или None, если в тексте нет ни фильтра, ни формы, ни размера."""
    if not text:
        return None
    req = {"filter": None, "filter_name": None, "intensity": None,
           "shape": None, "shape_name": None, "size": None}
    for code, name, pattern in FILTER_RE:
        if pattern.search(text):
            percent = PERCENT_RE.search(text)
            value = int(percent.group(1)) if percent else DEFAULT_PERCENT
            req.update(filter=code, filter_name=name, intensity=max(1, min(100, value)))
            break
    for code, name, pattern in SHAPE_RE:
        if pattern.search(text):
            req.update(shape=code, shape_name=name)
            break
    found = SIZE_RE.search(text)
    if found:
        width, height = (max(MIN_SIDE, min(MAX_SIDE, int(found.group(i)))) for i in (1, 2))
        req["size"] = (width, height)
    if not (req["filter"] or req["shape"] or req["size"]):
        return None
    return req


def leftover_words(text, req, chat_id=None):
    """Слова, которые не относятся к просьбе: если их много, это обычный разговор."""
    rest = text.lower().replace("ё", "е")
    for _, _, pattern in FILTER_RE + SHAPE_RE:
        rest = pattern.sub(" ", rest)
    rest = SIZE_RE.sub(" ", rest)
    rest = PERCENT_RE.sub(" ", rest)
    rest = SIZE_WORD.sub(" ", rest)
    stop = {w.replace("ё", "е") for w in STOP}
    if chat_id is not None:
        stop |= {w.lower().replace("ё", "е") for w in WORD.findall(bot_name(chat_id))}
    return [w for w in WORD.findall(rest) if w not in stop and not w.isdigit()]


def is_command(text, req, chat_id=None, direct=True):
    """Похоже ли сообщение на просьбу, а не на разговор. direct: картинка прямо в сообщении или ответе."""
    if not req or OTHER_REQUEST.match(text):
        return False
    if "?" in text and not direct:
        return False
    return len(leftover_words(text, req, chat_id)) <= (2 if direct else 1)


def describe(req):
    parts = []
    if req["filter"]:
        parts.append(f"Фильтр: {req['filter_name']} ({req['intensity']}%)")
    if req["shape"]:
        parts.append(f"Форма: {req['shape_name']}")
    if req["size"]:
        parts.append(f"Размер: {req['size'][0]}×{req['size'][1]}")
    return " · ".join(parts)


# =====================  ФИЛЬТРЫ  =====================
# Формулы те же, что в index.html: считаются без обрезки, потом смешиваются с оригиналом
# по силе фильтра, и только в конце значения зажимаются в 0..255.

def _lut(fn, strength):
    return [max(0, min(255, int(round(fn(v) * strength + v * (1 - strength))))) for v in range(256)]


def _linear(a, b, cap=None):
    def fn(v):
        value = v * a + b
        return min(cap, value) if cap is not None else value
    return fn


def _apply_curves(rgb, strength, red, green, blue):
    table = _lut(red, strength) + _lut(green, strength) + _lut(blue, strength)
    return rgb.point(table)


def filter_sunset(rgb, strength):
    return _apply_curves(rgb, strength, _linear(1.3, 30, 255), _linear(0.8, 10), _linear(0.6, 0))


def filter_pink(rgb, strength):
    return _apply_curves(rgb, strength, _linear(1.4, 40, 255), _linear(0.7, 0), _linear(1.2, 20, 255))


def filter_shadow(rgb, strength):
    def curve(mult, cap=None):
        def fn(v):
            value = v * 0.6 * mult
            if cap is not None:
                value = min(cap, value)
            return (value - 128) * 1.2 + 128
        return fn
    return _apply_curves(rgb, strength, curve(0.9), curve(0.8), curve(1.1, 255))


def filter_bw(rgb, strength):
    third = 1 / 3
    gray = rgb.convert("RGB", (third, third, third, 0, third, third, third, 0, third, third, third, 0))
    return Image.blend(rgb, gray, strength)


def filter_pixel(rgb, strength):
    block = max(2, int(round(10 * strength)))
    width, height = rgb.size
    small = rgb.resize((math.ceil(width / block), math.ceil(height / block)), Image.NEAREST)
    big = small.resize((small.width * block, small.height * block), Image.NEAREST).crop((0, 0, width, height))
    return Image.blend(rgb, big, strength)


FILTER_FUNCS = {"pixel": filter_pixel, "sunset": filter_sunset, "bw": filter_bw,
                "pink": filter_pink, "shadow": filter_shadow}


# =====================  ФОРМЫ  =====================

def _heart_points(width, height):
    raw = []
    for i in range(361):
        t = math.radians(i)
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
        raw.append((x, y))
    xs, ys = [p[0] for p in raw], [p[1] for p in raw]
    scale = 0.96 * min(width / (max(xs) - min(xs)), height / (max(ys) - min(ys)))
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    return [((x - cx) * scale + width / 2, (y - cy) * scale + height / 2) for x, y in raw]


def shape_mask(width, height, shape):
    """Маска формы (L). Рисуется в 4 раза крупнее и сжимается: края получаются гладкими."""
    k = 4
    big_w, big_h = width * k, height * k
    mask = Image.new("L", (big_w, big_h), 0)
    draw = ImageDraw.Draw(mask)
    if shape == "circle":
        radius = min(big_w, big_h) / 2
        draw.ellipse((big_w / 2 - radius, big_h / 2 - radius, big_w / 2 + radius, big_h / 2 + radius), fill=255)
    elif shape == "square":
        side = min(big_w, big_h)
        x, y = (big_w - side) / 2, (big_h - side) / 2
        draw.rectangle((x, y, x + side - 1, y + side - 1), fill=255)
    elif shape == "triangle":
        draw.polygon([(big_w / 2, 0), (0, big_h - 1), (big_w - 1, big_h - 1)], fill=255)
    elif shape == "heart":
        draw.polygon([(x * k, y * k) for x, y in _heart_points(width, height)], fill=255)
    return mask.resize((width, height), Image.BOX)


# =====================  ОБРАБОТКА  =====================

def process(data, req):
    """(байты, mime, расширение). С формой это PNG с прозрачностью, без неё JPEG."""
    try:
        image = Image.open(io.BytesIO(data))
        image = ImageOps.exif_transpose(image)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise BotError("Не смог открыть картинку. Пришли фото JPG, PNG или WebP.")
    image = image.convert("RGBA")
    if req["size"]:
        image = image.resize(req["size"], Image.LANCZOS)
    alpha = image.getchannel("A")
    if req["shape"]:
        alpha = ImageChops.multiply(alpha, shape_mask(image.width, image.height, req["shape"]))
    rgb = image.convert("RGB")
    if req["filter"]:
        rgb = FILTER_FUNCS[req["filter"]](rgb, req["intensity"] / 100)
    out = io.BytesIO()
    if req["shape"]:
        result = rgb.convert("RGBA")
        result.putalpha(alpha)
        box = alpha.point(lambda v: 255 if v > 8 else 0).getbbox()
        if box:
            result = result.crop(box)
        result.save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png", "png"
    rgb.save(out, "JPEG", quality=90)
    return out.getvalue(), "image/jpeg", "jpg"


def file_name(req, ext):
    label = {"pixel": "pixel", "sunset": "sunset", "bw": "bw", "pink": "pink", "shadow": "shadow"}.get(req["filter"], "processed")
    return f"gotik_ai_{label}_{int(time.time())}.{ext}"


# =====================  TELEGRAM  =====================

def _image_id(item):
    if item.get("photo"):
        return item["photo"][-1]["file_id"], item["photo"][-1].get("file_size", 0)
    doc = item.get("document") or {}
    if doc.get("mime_type", "").startswith("image/"):
        return doc["file_id"], doc.get("file_size", 0)
    return None, 0


def remember_image(chat_id, msg):
    """В личке присланную картинку можно обработать следующим сообщением, как в веб-чате."""
    if msg["chat"]["type"] != "private":
        return
    file_id, _ = _image_id(msg)
    if file_id:
        with lock:
            last_image[chat_id] = {"file_id": file_id, "time": time.time()}
            last_image.move_to_end(chat_id)
            while len(last_image) > 500:
                last_image.popitem(last=False)


def _source(chat_id, msg):
    """(file_id, прямая ли). Прямая: в самом сообщении или в том, на которое отвечают."""
    for item in (msg, msg.get("reply_to_message") or {}):
        file_id, size = _image_id(item)
        if file_id:
            if size > MAX_FILE:
                raise BotError("Файл слишком большой: боты получают только до 20 МБ.")
            return file_id, True
    if msg["chat"]["type"] == "private":
        found = last_image.get(chat_id)
        if found and time.time() - found["time"] < LAST_IMAGE_TTL:
            return found["file_id"], False
    return None, False


def try_handle(chat_id, msg):
    """Просьба обработать фото. None, если сообщение не об этом; "" если ответ уже отправлен."""
    text = msg.get("text") or msg.get("caption") or ""
    if not text:
        return None
    req = parse(text)
    wants_help = not req and len(text) < 80 and "?" not in text and WANTS_HELP.search(text)
    if not req and not wants_help:
        return None
    file_id, direct = _source(chat_id, msg)
    if not file_id:
        # фразы без картинки: подсказываем, только если это чистая просьба
        if req and is_command(text, req, chat_id, True) and not leftover_words(text, req, chat_id):
            return "Сначала пришли фото, потом напиши, что с ним сделать."
        return None
    if not req:
        return HINT
    if not is_command(text, req, chat_id, direct):
        return None
    send_result(chat_id, msg, download(file_id), req)
    return ""


def send_result(chat_id, msg, data, req):
    tg("sendChatAction", chat_id=chat_id, action="upload_photo")
    out, mime, ext = process(data, req)
    params = {"chat_id": chat_id, "caption": "✅ Готово\n" + html.escape(describe(req)), "parse_mode": "HTML",
              "reply_parameters": json.dumps({"message_id": msg.get("message_id", 0),
                                              "allow_sending_without_reply": True})}
    if ext == "png":  # документом, чтобы Telegram не залил прозрачность чёрным
        tg_upload("sendDocument", params, {"document": (file_name(req, ext), out, mime)}, timeout=90)
    else:
        tg_upload("sendPhoto", params, {"photo": (file_name(req, ext), out, mime)}, timeout=90)


# =====================  МИНИ-ПРИЛОЖЕНИЕ  =====================

def remember_app(user_id, data):
    with lock:
        last_app[user_id] = {"data": data, "time": time.time()}
        last_app.move_to_end(user_id)
        while len(last_app) > 30:
            last_app.popitem(last=False)


def app_image(user_id):
    found = last_app.get(user_id)
    if found and time.time() - found["time"] < LAST_IMAGE_TTL:
        return found["data"]
    return None


def app_result(data, req):
    """Ответ для приложения: картинка в base64 и подпись."""
    import base64
    out, mime, ext = process(data, req)
    return {"image": base64.b64encode(out).decode(), "mime": mime, "name": file_name(req, ext),
            "reply": "✅ Обработка завершена\n" + describe(req)}


def app_try(user_id, text):
    """Просьба из текстового сообщения приложения. None, если это не про картинку."""
    req = parse(text)
    if not req:
        if len(text) < 80 and "?" not in text and WANTS_HELP.search(text) and app_image(user_id):
            return {"reply": HINT}
        return None
    data = app_image(user_id)
    if not is_command(text, req, direct=bool(data)):
        return None
    if not data:
        if leftover_words(text, req):
            return None
        return {"reply": "Сначала загрузи изображение (кнопка «Фото»), потом напиши команду."}
    return app_result(data, req)
