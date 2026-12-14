"""Аудио по текстовым командам: эффекты, теги и обложка, поиск и скачивание треков, пост в канал.

Всё запускается фразами, кнопок для выбора нет:
  • «ускорь», «замедли 0.8», «8д», «реверб» (ответом на аудио или с аудио в одном сообщении)
  • «название: …», «исполнитель: …», «обложка» + картинка
  • «найди трек …», ссылка (YouTube, TikTok, Instagram…), «найди» ответом на голосовое
  • «запости в канал» / /post ответом на сообщение (только админы)
"""
import collections
import functools
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import requests

import media
from core import ALLOWED_USERS, OWNER_ID, BotError, download, is_owner, log, safe, send, tg, tg_upload, usage

# =====================  НАСТРОЙКИ  =====================

# Подпись под каждым отправленным треком
SPEEDUP_URL = os.environ.get("SPEEDUP_URL", "https://t.me/speedupaudioe")
TIPOKE_URL = os.environ.get("TIPOKE_URL", "https://t.me/tipokeee")
CAPTION = (f'<a href="{SPEEDUP_URL}">Speed Up Audio</a> | '
           f'<a href="{TIPOKE_URL}">Tipoke Music</a>')

# Канал для постов (@username или числовой id) и админы бота (id через запятую)
_ch = os.environ.get("CHANNEL_ID", "").strip()
CHANNEL = int(_ch) if _ch.lstrip("-").isdigit() else _ch
ADMINS = {x for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}

# Где искать аудио, по порядку. Если источник не работает, пробуем следующий.
PREFIX = {"youtube": "ytsearch", "soundcloud": "scsearch"}
SOURCES = [s.strip() for s in os.environ.get("SEARCH_SOURCES", "youtube,soundcloud").split(",")
           if s.strip() in PREFIX] or ["youtube", "soundcloud"]
ICON = {"youtube": "▶️", "soundcloud": "☁️"}

# Куки для yt-dlp (нужны, если YouTube блокирует серверный IP)
COOKIES_TMP = None
_cookies_src = os.environ.get("COOKIES_FILE")
if _cookies_src and Path(_cookies_src).exists():
    COOKIES_TMP = os.path.join(tempfile.gettempdir(), "cookies.txt")
    shutil.copyfile(_cookies_src, COOKIES_TMP)

MAX_TG_DOWNLOAD = 20 * 1024 * 1024   # лимит Bot API на скачивание файлов
MAX_TG_UPLOAD = 50 * 1024 * 1024     # лимит Bot API на отправку файлов
MAX_TRACK_DURATION = 10 * 60         # не качаем ролики длиннее 10 минут
MIN_SPEED, MAX_SPEED = 0.25, 3.0
AUDIO_EXT = (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac", ".wma", ".mp4a")
LAST_AUDIO_TTL = 2 * 3600            # «последний аудиофайл» в личке помнится 2 часа
# тяжёлые задачи (скачивание, ffmpeg) идут не больше двух сразу: на бесплатном Render мало памяти
JOBS = threading.BoundedSemaphore(int(os.environ.get("MEDIA_JOBS", "2")))


class TrackSkipped(Exception):
    """Трек не подошёл (слишком длинный и т.п.), сам источник при этом работает."""


# =====================  ПАМЯТЬ  =====================

last_audio: "collections.OrderedDict[int, dict]" = collections.OrderedDict()  # чат -> последний аудиофайл
RESULTS: "collections.OrderedDict[str, str]" = collections.OrderedDict()      # ключ кнопки -> ссылка
PENDING: "collections.OrderedDict[str, dict]" = collections.OrderedDict()     # посты, ждущие подтверждения


def _trim(store, limit):
    while len(store) > limit:
        store.popitem(last=False)


def audio_of(item):
    """Аудио из сообщения Telegram (audio или документ-аудио) в виде словаря. None, если его нет."""
    a = item.get("audio")
    if a:
        return {"file_id": a["file_id"], "size": a.get("file_size", 0), "name": a.get("file_name") or "",
                "title": a.get("title"), "artist": a.get("performer"), "mime": a.get("mime_type", ""),
                "time": time.time()}
    d = item.get("document")
    if d:
        name = d.get("file_name") or ""
        if d.get("mime_type", "").startswith("audio/") or name.lower().endswith(AUDIO_EXT):
            return {"file_id": d["file_id"], "size": d.get("file_size", 0), "name": name,
                    "title": None, "artist": None, "mime": d.get("mime_type", ""), "time": time.time()}
    return None


def image_of(item):
    """file_id картинки из сообщения (фото или файл-изображение)."""
    if item.get("photo"):
        return item["photo"][-1]["file_id"]
    d = item.get("document") or {}
    if d.get("mime_type", "").startswith("image/"):
        return d["file_id"]
    return None


def remember_audio(chat_id, msg):
    """Запоминает присланный аудиофайл: в личке к нему можно обратиться следующим сообщением."""
    a = audio_of(msg)
    if a:
        last_audio[chat_id] = a
        last_audio.move_to_end(chat_id)
        _trim(last_audio, 500)


def audio_source(chat_id, msg, private):
    """(аудио, прямое ли). Прямое: в самом сообщении или в том, на которое отвечают."""
    for item in (msg, msg.get("reply_to_message") or {}):
        a = audio_of(item)
        if a:
            return a, True
    if private:
        a = last_audio.get(chat_id)
        if a and time.time() - a["time"] < LAST_AUDIO_TTL:
            return a, False
    return None, False


# =====================  РАЗБОР ФРАЗ  =====================

def norm(text):
    return text.lower().replace("ё", "е")


FAST = re.compile(r"(?<!\w)(?:ускор\w*|быстрее|спид\s*-?ап\w*|speed\s*-?up|sped\s*-?up|nightcore|найткор\w*)", re.I)
SLOW = re.compile(r"(?<!\w)(?:замедл\w*|медленнее|слоу\w*|slow(?:ed)?(?:\s*down)?)(?!\w)", re.I)
REV = re.compile(r"(?<!\w)(?:ревер\w*|reverb|эхо)(?!\w)", re.I)
D8 = re.compile(r"(?<!\w)(?:8\s*-?\s*[dд]|восьмимерн\w*)(?!\w)", re.I)
COVER = re.compile(r"(?<!\w)(?:обложк\w*|артворк\w*|cover)(?!\w)", re.I)
SPEEDW = re.compile(r"(?<!\w)(?:скорост\w*|speed)(?!\w)", re.I)
MILD = re.compile(r"(?<!\w)(?:чуть|чутка|немного|слегка|капельк\w*)(?!\w)", re.I)
STRONG = re.compile(r"(?<!\w)(?:сильно|очень|намного|сильнее|максимально)(?!\w)", re.I)
MULT = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(?:[xх]|раз\w*)(?!\w)", re.I)
PCT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
NUM = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)(?![\w.,])")

# теги: значение берётся до конца строки, до следующего ключа или из кавычек
TAG_KEY = re.compile(r"(?<!\w)(назван\w*|исполнител\w*|автор\w*|артист\w*|т[еэ]ги?|переименуй\w*|назови\w*)(?!\w)", re.I)
EDIT_VERB = re.compile(r"(?<!\w)(?:поменя\w*|измени\w*|смени\w*|замени\w*|постав\w*|переименуй\w*|назови\w*|пусть)", re.I)
TAGS_COLON = re.compile(r"(?<!\w)(?:назван\w*|исполнител\w*|автор\w*|артист\w*|т[еэ]ги?)[ \t]*[:=]", re.I)
TAGS_DASH = re.compile(r"(?<!\w)т[еэ]ги?[ \t]+[^\n]+? [-–—] ", re.I)

# слова, которые не считаются «лишним текстом» в просьбе
STOP = set("""и а в на до по с со же ну ка бы еще теперь только вот это этот эту этого тот его ее мне мой моя мою
свой пожалуйста плиз плз давай можешь можно сделай сделайте добавь добавить добавьте поставь поставить поменяй
измени смени замени трек трека треку песню песня песни аудио файл звук звука эффект эффекты клоп скорость
скорости тон раз раза the a to x х и/или тоже""".split())


def parse_artist_title(text):
    """'Исполнитель - Название' -> (artist, title)."""
    if " - " in text:
        artist, title = (x.strip() for x in text.split(" - ", 1))
        return artist, title
    return "", text.strip()


def extract_tags(text):
    """(название, исполнитель, текст без значений тегов)."""
    title = artist = None
    out, pos = [], 0
    for m in TAG_KEY.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        tail = text[m.end():]
        lead = re.match(r"[ \t]*(?:(?:на|в|как)(?!\w))?[ \t]*[:=—–-]?[ \t]*", tail)
        body = tail[lead.end():]
        q = re.match(r"[«\"“'](.+?)[»\"”']", body)
        if q:
            value, used = q.group(1), lead.end() + q.end()
        else:
            line = body.split("\n", 1)[0]
            nxt = TAG_KEY.search(line)
            if nxt:
                line = line[:nxt.start()]
            value, used = line, lead.end() + len(line)
        pos = m.end() + used
        value = value.strip(" \t.,;!")
        if not value:
            continue
        word = norm(m.group(1))
        if word.startswith(("исполн", "автор", "артист")):
            artist = value
        elif word.startswith("назва"):
            title = value
        else:                                   # теги / переименуй / назови: «Исполнитель - Название»
            a, t = parse_artist_title(value)
            title, artist = t or title, a or artist
    out.append(text[pos:])
    return title, artist, "".join(out)


def parse_request(text):
    """Что просят сделать с аудио. None, если это не просьба про аудио."""
    title = artist = None
    if EDIT_VERB.search(text) or TAGS_COLON.search(text) or TAGS_DASH.search(text):
        title, artist, text = extract_tags(text)
    t = norm(text)
    eightd, t = bool(D8.search(t)), D8.sub(" ", t)
    reverb, t = bool(REV.search(t)), REV.sub(" ", t)
    cover, t = bool(COVER.search(t)), COVER.sub(" ", t)
    fast, slow = FAST.search(t), SLOW.search(t)
    if fast and slow:
        direction = "fast" if fast.start() < slow.start() else "slow"
    else:
        direction = "fast" if fast else "slow" if slow else None
    t = SLOW.sub(" ", FAST.sub(" ", t))
    speed_word, t = bool(SPEEDW.search(t)), SPEEDW.sub(" ", t)
    level = -1 if MILD.search(t) else 1 if STRONG.search(t) else 0
    t = STRONG.sub(" ", MILD.sub(" ", t))

    number = percent = None
    m = MULT.search(t)
    if m:
        number, t = float(m[1].replace(",", ".")), MULT.sub(" ", t, count=1)
    else:
        p = PCT.search(t)
        if p:
            percent, t = float(p[1].replace(",", ".")), PCT.sub(" ", t, count=1)
        elif direction or speed_word:
            n = NUM.search(t)
            if n:
                number, t = float(n[1].replace(",", ".")), NUM.sub(" ", t, count=1)

    speed = 1.0
    if number is not None:
        speed = 1 / number if direction == "slow" and number > 1 else number
    elif percent is not None and direction:
        speed = 1 + percent / 100 if direction == "fast" else 1 - percent / 100
    elif direction == "fast":
        speed = {-1: 1.1, 0: 1.25, 1: 1.5}[level]
    elif direction == "slow":
        speed = {-1: 0.92, 0: 0.85, 1: 0.7}[level]
    if abs(speed - 1) > 1e-9 and not MIN_SPEED <= speed <= MAX_SPEED:
        raise BotError(f"Скорость должна быть от {MIN_SPEED:g} до {MAX_SPEED:g}, например: ускорь 1.5")

    words = [w for w in re.findall(r"[^\W\d_]+", t) if w not in STOP]
    fx = abs(speed - 1) > 1e-9 or reverb or eightd
    if not (fx or title or artist or cover):
        return None
    return {"speed": speed, "reverb": reverb, "eightd": eightd, "title": title, "artist": artist,
            "cover": cover, "fx": fx, "leftover": words}


# =====================  FFMPEG  =====================

def run_ffmpeg(*args, timeout=240):
    try:
        r = subprocess.run([media.ffmpeg_path(), "-v", "error", "-y", *args],
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("ffmpeg завис")
    if r.returncode != 0:
        log.warning("ffmpeg: %s", r.stderr.decode(errors="ignore")[-400:])
        raise RuntimeError("ffmpeg не смог обработать файл")


def meta_args(title, artist):
    args = ["-id3v2_version", "3", "-metadata", f"title={title}"]
    if artist:
        args += ["-metadata", f"artist={artist}"]
    return args


def cover_map_args(cover, keep=True):
    """Обложка: новая (вторым входом), старая из файла или никакой."""
    if cover:
        return ["-map", "1:0", "-c:v", "copy",
                "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    if keep:
        return ["-map", "0:v:0?", "-c:v", "copy"]
    return []


def retag(src, dst, title, artist, copy=True, cover=None, keep_cover=True):
    """Меняет теги и обложку. copy=True: звук без перекодирования (только для mp3)."""
    inputs = ["-i", str(src)] + (["-i", str(cover)] if cover else [])
    codec = ["-c:a", "copy"] if copy else ["-c:a", "libmp3lame", "-b:a", "256k"]
    run_ffmpeg(*inputs, "-map", "0:a:0", *cover_map_args(cover, keep_cover),
               *codec, *meta_args(title, artist), str(dst))


def build_filter(speed, reverb, eightd):
    f = ["aresample=44100"]
    if abs(speed - 1) > 1e-9:
        f += [f"asetrate={round(44100 * speed)}", "aresample=44100"]
    if eightd:
        f.append("apulsator=mode=sine:hz=0.125:offset_l=0:offset_r=0.5:amount=0.9")
    if reverb:
        f.append("aecho=0.8:0.88:60|120|200|320|480:0.35|0.3|0.25|0.2|0.15")
    f.append("alimiter=limit=0.95")
    return ",".join(f)


def apply_effects(src, dst, req, title, artist, cover=None, keep_cover=True):
    inputs = ["-i", str(src)] + (["-i", str(cover)] if cover else [])
    run_ffmpeg(*inputs, "-map", "0:a:0", *cover_map_args(cover, keep_cover), "-ac", "2",
               "-af", build_filter(req["speed"], req["reverb"], req["eightd"]),
               "-c:a", "libmp3lame", "-b:a", "192k", *meta_args(title, artist), str(dst))


def make_square_jpg(raw, dst, size):
    vf = f"crop='min(iw,ih)':'min(iw,ih)',scale={size}:{size}"
    run_ffmpeg("-i", str(raw), "-vf", vf, "-frames:v", "1", "-q:v", "3", str(dst), timeout=60)


def prepare_cover(raw, tmp):
    """Из любой картинки: квадратная обложка (600 px) и миниатюра для Telegram (320 px)."""
    cover, thumb = tmp / "cover.jpg", tmp / "thumb.jpg"
    try:
        make_square_jpg(raw, cover, 600)
        make_square_jpg(raw, thumb, 320)
        return cover, thumb
    except Exception:
        log.warning("Обложка не обработана", exc_info=True)
        return None, None


@functools.lru_cache(maxsize=1)
def ffmpeg_dir():
    """Папка, где ffmpeg называется именно «ffmpeg»: так его находит yt-dlp."""
    path = Path(media.ffmpeg_path())
    if path.name == "ffmpeg":
        return str(path.parent)
    folder = Path(tempfile.gettempdir()) / "ffbin"
    folder.mkdir(exist_ok=True)
    link = folder / "ffmpeg"
    if not link.exists():
        try:
            os.symlink(path, link)
        except OSError:
            shutil.copy(path, link)
            link.chmod(0o755)
    return str(folder)


# =====================  ОТПРАВКА  =====================

def safe_name(name):
    return re.sub(r'[\\/:*?"<>|]+', "", name).strip()[:100] or "track"


def status_start(chat_id, text):
    try:
        return tg("sendMessage", chat_id=chat_id, text=text)["message_id"]
    except Exception:
        return None


def status_done(chat_id, message_id):
    if message_id:
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=message_id)
        except Exception:
            pass


def send_mp3(chat_id, mp3, title, artist, thumb=None, reply_to=None):
    """Отправляет mp3 с подписью-ссылками. Возвращает описание отправленного аудио."""
    if mp3.stat().st_size > MAX_TG_UPLOAD:
        raise BotError("Файл больше 50 МБ, Telegram не даёт его отправить.")
    name = safe_name(f"{artist} - {title}" if artist else title)
    data = {"chat_id": chat_id, "title": title[:64], "caption": CAPTION, "parse_mode": "HTML"}
    if artist:
        data["performer"] = artist[:64]
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    files = {"audio": (f"{name}.mp3", mp3.read_bytes(), "audio/mpeg")}
    if thumb:
        data["thumbnail"] = "attach://thumb"
        files["thumb"] = ("thumb.jpg", thumb.read_bytes(), "image/jpeg")
    sent = tg_upload("sendAudio", data, files, timeout=240)
    return audio_of(sent)


# =====================  ЭФФЕКТЫ, ТЕГИ, ОБЛОЖКА  =====================

def tags_of(src):
    """Название и исполнитель из метаданных или имени файла вида «Исполнитель - Название»."""
    title, artist = src.get("title"), src.get("artist")
    if not title:
        artist_guess, title = parse_artist_title(Path(src.get("name") or "").stem or "Track")
        artist = artist or artist_guess
    return title, artist or ""


def process_audio(chat_id, msg, src, req, cover_id):
    if src["size"] and src["size"] > MAX_TG_DOWNLOAD:
        raise BotError("Файл больше 20 МБ, Telegram не даёт мне его скачать.")
    title, artist = tags_of(src)
    title, artist = req["title"] or title, req["artist"] or artist
    is_mp3 = src["name"].lower().endswith(".mp3") or src["mime"] == "audio/mpeg"
    reply_to = msg.get("message_id") if msg["chat"]["type"] != "private" else None
    tg("sendChatAction", chat_id=chat_id, action="upload_document")
    status = status_start(chat_id, "⏳ Обрабатываю, это может занять до минуты...")
    try:
        with JOBS, tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            source = tmp / "input"
            source.write_bytes(download(src["file_id"]))
            cover = thumb = None
            if cover_id:
                raw = tmp / "cover_raw"
                raw.write_bytes(download(cover_id))
                cover, thumb = prepare_cover(raw, tmp)
                if not cover:
                    raise BotError("Не смог обработать картинку для обложки.")
            out = tmp / "result.mp3"

            def build(keep):
                if req["fx"]:
                    apply_effects(source, out, req, title, artist, cover, keep)
                else:                                   # только теги и обложка
                    retag(source, out, title, artist, copy=is_mp3, cover=cover, keep_cover=keep)

            try:
                build(True)
            except RuntimeError:                        # старая обложка файла могла помешать
                build(False)
            sent = send_mp3(chat_id, out, title, artist, thumb, reply_to)
    except RuntimeError:
        raise BotError("Не получилось обработать файл. Попробуй другой.")
    finally:
        status_done(chat_id, status)
    if sent:                                            # к результату можно применить ещё эффекты
        sent["time"] = time.time()
        last_audio[chat_id] = sent
        _trim(last_audio, 500)
    return ""


HINT = ("Пришли аудиофайл или ответь на него фразой: «ускорь», «замедли 0.8», «8д», «реверб». "
        "Можно сразу несколько: «замедли и добавь реверб». Теги: «название: …», «исполнитель: …». "
        "Обложка: «обложка» с картинкой.")


def handle_effects(chat_id, msg, text):
    """Просьба про аудио. None, если сообщение не об этом."""
    private = msg["chat"]["type"] == "private"
    own = audio_of(msg)
    req = parse_request(text) if text else None
    reply = msg.get("reply_to_message") or {}
    if not req:
        if own and private and not text:
            remember_audio(chat_id, msg)
            if msg.get("audio"):
                import extras
                extras.remember_track(chat_id, msg)
            return ("Запомнил файл. Напиши, что сделать: «ускорь», «замедли», «8д», «реверб», "
                    "«название: …», или ответь «обложка» картинкой.")
        return None
    src, direct = audio_source(chat_id, msg, private)
    if not src:
        # просьба без аудио: подсказываем, только если это чистая команда, а не обычный разговор
        return HINT if not req["leftover"] and len(text) < 80 else None
    if len(req["leftover"]) > (1 if direct else 0) or ("?" in text and not direct):
        return None                                      # похоже на обычный разговор
    cover_id = image_of(msg) or image_of(reply)
    if req["cover"] and not cover_id:
        raise BotError("Для обложки пришли картинку с подписью «обложка» или ответь «обложка» на картинку.")
    if not req["cover"]:
        cover_id = None
    if own and private:
        remember_audio(chat_id, msg)
    return process_audio(chat_id, msg, src, req, cover_id)


# =====================  ПОИСК И СКАЧИВАНИЕ  =====================

def ydl_opts(**extra):
    opts = {"quiet": True, "no_warnings": True, "ffmpeg_location": ffmpeg_dir()}
    if COOKIES_TMP:
        opts["cookiefile"] = COOKIES_TMP
    opts.update(extra)
    return opts


def clean_title(title):
    return re.sub(r"\s*[\(\[](official|lyrics?|audio|video|music video|hd|4k)[^\)\]]*[\)\]]",
                  "", title, flags=re.I).strip()


def guess_tags(info):
    """(название, исполнитель) из метаданных источника."""
    title = clean_title(info.get("track") or info.get("title") or "Track")
    artist = info.get("artist") or ""
    if not artist:
        if " - " in title:
            artist, title = parse_artist_title(title)
        else:
            artist = (info.get("uploader") or info.get("channel") or "").removesuffix(" - Topic")
    return title, artist


def explain_error(e):
    s = str(e)
    if "Sign in to confirm" in s or "not a bot" in s:
        return "YouTube блокирует сервер (нужны cookies, см. README)"
    first = s.strip().splitlines()[0] if s.strip() else type(e).__name__
    return first[:160]


def _search(query, per_source=3):
    """Ищет аудио во всех источниках: сначала YouTube, потом SoundCloud."""
    usage("music")
    from yt_dlp import YoutubeDL
    results = []
    for src in SOURCES:
        try:
            with YoutubeDL(ydl_opts(extract_flat=True)) as ydl:
                info = ydl.extract_info(f"{PREFIX[src]}{per_source}:{query}", download=False)
            for e in (info.get("entries") or []) if info else []:
                if e and (e.get("url") or e.get("id")):
                    e["_src"] = src
                    results.append(e)
        except Exception:
            log.warning("Поиск не удался (%s)", src, exc_info=True)
    return results


def entry_url(e):
    u = e.get("url") or ""
    return u if u.startswith("http") else f"https://www.youtube.com/watch?v={e['id']}"


def _download_mp3(url, out_dir):
    """Скачивает аудио целиком и конвертирует в mp3."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import match_filter_func
    opts = ydl_opts(
        format="bestaudio/best", outtmpl=os.path.join(out_dir, "track.%(ext)s"), noplaylist=True,
        max_filesize=100 * 1024 * 1024,
        match_filter=match_filter_func(f"duration <= {MAX_TRACK_DURATION}"),
        postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    )
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    mp3 = Path(out_dir) / "track.mp3"
    if not mp3.exists():
        raise TrackSkipped("трек слишком длинный или недоступен")
    return mp3, info or {}


def _download_best(entries, out_dir):
    """Пробует результаты по очереди. Если источник сломан, переходит к следующему."""
    failed, last = set(), None
    for e in entries:
        if e["_src"] in failed:
            continue
        d = e.get("duration")
        if d and d > MAX_TRACK_DURATION:
            continue
        for p in Path(out_dir).glob("track.*"):
            p.unlink(missing_ok=True)
        try:
            mp3, info = _download_mp3(entry_url(e), out_dir)
            return mp3, info, e
        except TrackSkipped as ex:
            last = ex
        except Exception as ex:
            log.warning("Скачивание не удалось (%s): %s", e["_src"], safe(ex))
            last = ex
            failed.add(e["_src"])
    raise last or RuntimeError("не нашёл подходящий трек")


def _download_sample(url, out_dir):
    """Первая минута по ссылке: только для распознавания."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import download_range_func
    opts = ydl_opts(format="bestaudio/best", outtmpl=os.path.join(out_dir, "dl.%(ext)s"), noplaylist=True,
                    download_ranges=download_range_func(None, [(0, 60)]), max_filesize=100 * 1024 * 1024)
    with YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    files = [p for p in Path(out_dir).glob("dl.*") if p.suffix != ".part"]
    if not files:
        raise RuntimeError("Не удалось скачать по ссылке")
    return files[0]


def fetch_image(url, dst):
    try:
        r = requests.get(url, timeout=15)
        if r.status_code != 200:
            return False
        dst.write_bytes(r.content)
        return True
    except requests.RequestException:
        log.warning("Обложка не скачалась", exc_info=True)
        return False


def finalize_and_send(chat_id, folder, mp3, title, artist, cover_url=None, reply_to=None):
    """Вшивает теги и обложку в скачанный mp3 и отправляет."""
    tmp = Path(folder)
    cover = thumb = None
    if cover_url:
        raw = tmp / "cover_raw"
        if fetch_image(cover_url, raw):
            cover, thumb = prepare_cover(raw, tmp)
    final = tmp / "final.mp3"
    try:
        retag(mp3, final, title, artist, cover=cover)
    except RuntimeError:
        log.warning("Теги с обложкой не вшились, пробую без неё", exc_info=True)
        thumb = None
        retag(mp3, final, title, artist, keep_cover=False)
    send_mp3(chat_id, final, title, artist, thumb, reply_to)


def remember_result(e):
    key = uuid.uuid4().hex[:8]
    RESULTS[key] = entry_url(e)
    _trim(RESULTS, 1000)
    return key


def send_alternatives(chat_id, entries, used):
    alts = [e for e in entries if e is not used][:5]
    if not alts:
        return
    rows = []
    for e in alts:
        d = e.get("duration")
        dur = f" ({int(d) // 60}:{int(d) % 60:02d})" if d else ""
        title = (e.get("title") or "без названия")[:46]
        rows.append([{"text": f"{ICON.get(e['_src'], '🎵')} {title}{dur}",
                      "callback_data": f"dl:{remember_result(e)}"}])
    tg("sendMessage", chat_id=chat_id, text="Не тот трек? Другие варианты (нажми, чтобы получить аудио):",
       reply_markup={"inline_keyboard": rows})


def send_found(chat_id, msg, query, cover_url=None, tags=None):
    """Ищет трек, скачивает и присылает mp3. True, если получилось.

    tags = (название, исполнитель), если они уже известны (например, от Shazam)."""
    reply_to = msg.get("message_id") if msg["chat"]["type"] != "private" else None
    tg("sendChatAction", chat_id=chat_id, action="upload_document")
    status = status_start(chat_id, "🔎 Ищу и скачиваю аудио...")
    entries, used = [], None
    try:
        with JOBS:
            entries = _search(query)
            if not entries:
                return False
            with tempfile.TemporaryDirectory() as folder:
                mp3, info, used = _download_best(entries, folder)
                title, artist = tags or guess_tags(info)
                finalize_and_send(chat_id, folder, mp3, title, artist,
                                  cover_url or info.get("thumbnail"), reply_to)
    except BotError:
        raise
    except Exception as e:
        log.warning("Трек не скачался: %s", safe(e), exc_info=True)
        return False
    finally:
        status_done(chat_id, status)
    send_alternatives(chat_id, entries, used)
    return True


def download_url(chat_id, url):
    """Кнопка «другой вариант»: скачивает конкретную ссылку."""
    status = status_start(chat_id, "⬇️ Скачиваю аудио...")
    try:
        with JOBS, tempfile.TemporaryDirectory() as folder:
            mp3, info = _download_mp3(url, folder)
            title, artist = guess_tags(info)
            finalize_and_send(chat_id, folder, mp3, title, artist, info.get("thumbnail"))
    except Exception as e:
        log.warning("Скачивание по кнопке не удалось: %s", safe(e), exc_info=True)
        send(chat_id, f"⚠️ Не получилось скачать: {explain_error(e)}")
    finally:
        status_done(chat_id, status)


# ---------- ссылки (YouTube, TikTok, Instagram...) ----------

URL_RE = re.compile(r"https?://\S+")
FIND_WORDS = {"найди", "найти", "узнай", "определи", "что", "за", "трек", "песня", "песню", "музыка",
              "музыку", "эта", "этот", "это", "пожалуйста", "плиз", "мне", "клоп", "тут", "играет", "из"}


def link_of(text):
    """(ссылка, явная ли просьба «найди»). None, если в тексте не только ссылка."""
    m = URL_RE.search(text)
    if not m:
        return None
    rest = norm(URL_RE.sub(" ", text))
    words = re.findall(r"[^\W\d_]+", rest)
    if any(w not in FIND_WORDS for w in words):
        return None
    asked = any(w in ("найди", "найти", "узнай", "определи") for w in words) or {"что", "за"} <= set(words)
    return m.group(0), asked


def recognize_link(chat_id, msg, url):
    """Песня из видео по ссылке: узнаём и присылаем аудио."""
    import extras
    tg("sendChatAction", chat_id=chat_id, action="typing")
    status = status_start(chat_id, "🔎 Слушаю...")
    try:
        with JOBS, tempfile.TemporaryDirectory() as folder:
            path = _download_sample(url, folder)
            clip = media.audio_clip(path.read_bytes())
        if not clip:
            raise BotError("В этом видео нет звука.")
        song = extras.identify(clip)
    except BotError:
        raise
    except Exception as e:
        log.warning("Ссылка не обработана: %s", safe(e), exc_info=True)
        raise BotError(f"Не получилось обработать ссылку: {explain_error(e)}")
    finally:
        status_done(chat_id, status)
    if not song:
        return "😕 Не смог узнать трек по этой ссылке."
    tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
       text=f"🎧 Это <b>{html.escape(song['artist'])}</b> — {html.escape(song['title'])}")
    return extras.send_track(chat_id, msg, f"{song['artist']} {song['title']}",
                             cover=song.get("cover"), tags=(song["title"], song["artist"]))


# =====================  ПОСТ В КАНАЛ  =====================

POST_RE = re.compile(r"^\s*(?:(?:\S+[\s,]+){0,2}?(?:запости|опубликуй|выложи|закинь)\s+(?:это\s+)?(?:в|на)\s+канал"
                     r"|/post(?:@\w+)?)(?!\w)(.*)", re.I | re.S)
BTN_RE = re.compile(r"^(?P<text>.+?)\s+[-–—]\s+(?P<url>(?:https?://|t\.me/)\S+)$")


def can_post(user):
    return str(user.get("id")) in ADMINS or is_owner(user)


def parse_buttons(text):
    """Каждая строка: ряд кнопок. Кнопки в ряду разделяются знаком |."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        row = []
        for part in line.split("|"):
            m = BTN_RE.match(part.strip())
            if not m:
                return None
            url = m["url"]
            if url.startswith("t.me/"):
                url = "https://" + url
            row.append((m["text"].strip(), url))
        rows.append(row)
    return rows or None


def post_request(chat_id, msg):
    """Ответом на сообщение: показывает превью поста и просит подтвердить публикацию."""
    user = msg.get("from", {})
    text = msg.get("text") or msg.get("caption") or ""
    m = POST_RE.match(text)
    if not m:
        return None
    if not CHANNEL or not (ADMINS or OWNER_ID):
        raise BotError("Посты не настроены: задай CHANNEL_ID и ADMIN_IDS (или OWNER_ID) в настройках.")
    if not can_post(user):
        raise BotError("Эта функция только для админов бота.")
    target = msg.get("reply_to_message")
    if not target:
        raise BotError("Ответь этой фразой на сообщение, которое надо опубликовать. Кнопки пиши строками ниже: "
                       "Текст - https://ссылка (несколько в ряд через |).")
    rows = parse_buttons(m.group(1))
    if m.group(1).strip() and not rows:
        raise BotError("Не разобрал кнопки. Формат строки: Текст - https://ссылка")
    markup = {"inline_keyboard": [[{"text": t, "url": u} for t, u in row] for row in rows]} if rows else None
    token = uuid.uuid4().hex[:10]
    PENDING[token] = {"user": user.get("id"), "chat": msg["chat"]["id"],
                      "message": target["message_id"], "markup": markup}
    _trim(PENDING, 100)
    extra = {"reply_markup": markup} if markup else {}
    tg("copyMessage", chat_id=chat_id, from_chat_id=msg["chat"]["id"], message_id=target["message_id"], **extra)
    tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
       text=f"👆 Так пост будет выглядеть в канале <b>{html.escape(str(CHANNEL))}</b>. Публикуем?",
       reply_markup={"inline_keyboard": [[{"text": "✅ Опубликовать", "callback_data": f"post:ok:{token}"},
                                          {"text": "❌ Отмена", "callback_data": f"post:no:{token}"}]]})
    return ""


# =====================  КНОПКИ (callback_query)  =====================

def answer_cb(query_id, text="", alert=False):
    try:
        tg("answerCallbackQuery", callback_query_id=query_id, text=text, show_alert=alert)
    except Exception:
        pass


def on_callback(cb):
    """Нажатия на кнопки: «другой вариант трека» и подтверждение поста."""
    try:
        user, data, qid = cb.get("from", {}), cb.get("data", ""), cb["id"]
        message = cb.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if ALLOWED_USERS and str(user.get("id")) not in ALLOWED_USERS:
            return answer_cb(qid, "Нет доступа", True)
        if data.startswith("dl:"):
            url = RESULTS.get(data[3:])
            if not url:
                return answer_cb(qid, "Результат устарел, повтори поиск", True)
            answer_cb(qid, "Скачиваю...")
            download_url(chat_id, url)
        elif data.startswith("post:"):
            _, action, token = data.split(":", 2)
            job = PENDING.get(token)
            if not job:
                return answer_cb(qid, "Превью устарело, повтори команду", True)
            if user.get("id") != job["user"] or not can_post(user):
                return answer_cb(qid, "Нет доступа", True)
            PENDING.pop(token, None)
            answer_cb(qid)
            if action == "no":
                result = "Отменено."
            else:
                extra = {"reply_markup": job["markup"]} if job["markup"] else {}
                try:
                    tg("copyMessage", chat_id=CHANNEL, from_chat_id=job["chat"], message_id=job["message"], **extra)
                    result = "✅ Пост опубликован!"
                except Exception as e:
                    log.warning("Пост не опубликован: %s", safe(e))
                    result = ("⚠️ Не получилось опубликовать. Проверь, что бот админ канала с правом "
                              "публикации и CHANNEL_ID указан верно.")
            tg("editMessageText", chat_id=chat_id, message_id=message["message_id"], text=result)
        else:
            answer_cb(qid)
    except Exception as e:
        log.error("Ошибка кнопки: %s", safe(e))


# =====================  ТОЧКИ ВХОДА ДЛЯ bot.py  =====================

def explicit(msg):
    """В группе: это просьба к боту и без обращения по имени (аудио рядом + чистая команда, «найди» + ссылка)."""
    text = msg.get("text") or msg.get("caption") or ""
    if not text:
        return False
    try:
        req = parse_request(text)
    except BotError:
        return audio_of(msg.get("reply_to_message") or {}) is not None
    if req and not req["leftover"] and audio_source(msg["chat"]["id"], msg, False)[0]:
        return True
    link = link_of(text)
    return bool(link and link[1])


def try_handle(chat_id, msg):
    """Просьбы про аудио, ссылки и посты. None, если сообщение не для этого модуля."""
    text = msg.get("text") or msg.get("caption") or ""
    if text and POST_RE.match(text):
        return post_request(chat_id, msg)
    result = handle_effects(chat_id, msg, text)
    if result is not None:
        return result
    link = link_of(text) if text else None
    if link:
        return recognize_link(chat_id, msg, link[0])
    return None
