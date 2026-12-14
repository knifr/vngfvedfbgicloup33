"""Видео, документы и рисование."""
import base64
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from xml.etree import ElementTree

import requests

from core import (CF_ACCOUNT_ID, CF_API_TOKEN, CF_BASE, TEXT_MODEL, BotError, chat, download,
                  log, transcribe, usage)

DOC_LIMIT = 8000  # сколько символов документа отдаём ИИ
last_draw = {}
draw_lock = threading.Lock()


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".3gp", ".gif")


def is_video_file(file):
    """Видео или GIF, присланные как документ (файлом)."""
    name = (file.get("file_name") or "").lower()
    mime = file.get("mime_type") or ""
    return mime.startswith("video/") or mime == "image/gif" or name.endswith(VIDEO_EXT)


def probe_duration(path):
    """Длительность файла в секундах или None."""
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", path], capture_output=True,
                       text=True, timeout=30)
    found = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not found:
        return None
    return int(found[1]) * 3600 + int(found[2]) * 60 + float(found[3])


def video_from_bytes(data, duration=None, sound=True):
    """Кадры (сеткой), текст речи и исходный файл (если в нём есть звук) из видео или GIF.
    Короткому ролику хватает 4 кадров (2x2), длинному берём 9 (3x3). Звука может не быть."""
    ffmpeg = ffmpeg_path()
    with tempfile.TemporaryDirectory() as folder:
        source, grid, track = (os.path.join(folder, n) for n in ("in.bin", "grid.jpg", "sound.ogg"))
        with open(source, "wb") as f:
            f.write(data)
        duration = max(float(duration or probe_duration(source) or 4), 0.5)
        side, width = (2, 384) if duration <= 6 else (3, 320)
        base = [ffmpeg, "-v", "error", "-y", "-i", source]
        subprocess.run(base + ["-vf", f"fps={side * side}/{duration:.3f},scale={width}:-2,tile={side}x{side}",
                               "-frames:v", "1", grid], capture_output=True, timeout=120)
        if not os.path.exists(grid):
            raise BotError("Не смог открыть это видео.")
        with open(grid, "rb") as f:
            image = f.read()
        audio, speech = None, ""
        if sound:
            # звука может не быть: тогда файл не появится
            subprocess.run(base + ["-vn", "-t", "600", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", track],
                           capture_output=True, timeout=120)
            if os.path.exists(track) and os.path.getsize(track) > 1000:
                with open(track, "rb") as f:
                    compact = f.read()
                audio = data  # для анализа звука берём исходный файл: opus уже сжат и теряет детали
                try:
                    speech = transcribe(compact)
                except BotError as e:
                    log.warning("Звук видео не распознан: %s", e)
    return image, speech, audio


def extract_video(video):
    """Видео из Telegram (video, video_note, animation или документ): кадры, речь, звук."""
    if video.get("file_size", 0) > 20 * 1024 * 1024:
        raise BotError("Видео слишком большое: Telegram отдаёт ботам файлы только до 20 МБ.")
    return video_from_bytes(download(video["file_id"]), video.get("duration"))


def flatten(data):
    """Картинка с прозрачностью (стикер, PNG, WebP) на белом фоне, JPEG до 1280 px."""
    try:
        from PIL import Image
        image = Image.open(io.BytesIO(data))
        image.seek(0)
        image = image.convert("RGBA")
        background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, image).convert("RGB")
        image.thumbnail((1280, 1280))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception as e:
        log.warning("Pillow не открыл картинку, пробую ffmpeg: %s", e)
        return convert_image(data, "scale='min(1280,iw)':-2")


def sticker_image(sticker):
    """(JPEG или None, описание) для стикера.
    Обычный стикер (WebP) открываем как картинку, видеостикер (WebM) как короткое видео,
    анимированный (TGS) показываем по его превью. Эмодзи стикера говорит о настроении."""
    parts = []
    if sticker.get("emoji"):
        parts.append(f"эмодзи {sticker['emoji']}")
    if sticker.get("set_name"):
        parts.append(f"набор {sticker['set_name']}")
    note = ", ".join(parts) or "без описания"
    try:
        if sticker.get("is_video"):
            image = video_from_bytes(download(sticker["file_id"]), sound=False)[0]
        elif sticker.get("is_animated"):
            thumb = sticker.get("thumbnail") or sticker.get("thumb")
            image = flatten(download(thumb["file_id"])) if thumb else None
            note += ", анимированный"
        else:
            image = flatten(download(sticker["file_id"]))
        return image, note
    except Exception as e:
        log.warning("Стикер не открылся: %s", e)
        return None, note


def convert_image(data, filters):
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.img"), os.path.join(folder, "out.jpg")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vf", filters,
                        "-frames:v", "1", result], capture_output=True, timeout=60)
        if not os.path.exists(result):
            raise BotError("Не смог обработать картинку.")
        with open(result, "rb") as f:
            return f.read()


def to_ogg(data):
    """Любую запись из браузера превращает в ogg для распознавания."""
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.bin"), os.path.join(folder, "out.ogg")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vn", "-t", "300",
                        "-ac", "1", "-c:a", "libopus", "-b:a", "32k", result],
                       capture_output=True, timeout=60)
        if not os.path.exists(result):
            raise BotError("Не смог открыть запись.")
        with open(result, "rb") as f:
            return f.read()


def audio_clip(data):
    """Первые 15 секунд звука для распознавания песни. None, если звука нет."""
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.bin"), os.path.join(folder, "out.wav")
        with open(source, "wb") as f:
            f.write(data)
        subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vn", "-t", "15",
                        "-ac", "1", "-ar", "22050", result], capture_output=True, timeout=60)
        if not os.path.exists(result) or os.path.getsize(result) < 2000:
            return None
        with open(result, "rb") as f:
            return f.read()


def read_member(archive, name, budget):
    budget[0] -= archive.getinfo(name).file_size
    if budget[0] < 0:
        raise BotError("Документ слишком большой после распаковки.")
    return archive.read(name)


def office_text(data, ext):
    """Текст из docx, xlsx, pptx (это zip-архивы с XML)."""
    budget = [30 * 1024 * 1024]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()

        def texts(name, paragraph):
            root = ElementTree.fromstring(read_member(z, name, budget))
            return ["".join(t.text or "" for t in p.iter() if t.tag.endswith("}t"))
                    for p in root.iter() if p.tag.endswith("}" + paragraph)]

        def numbered(pattern):
            return sorted((n for n in names if re.fullmatch(pattern, n)),
                          key=lambda n: int(re.findall(r"\d+", n)[-1]))

        if ext == "docx":
            return "\n".join(texts("word/document.xml", "p"))
        if ext == "pptx":
            return "\n\n".join("\n".join(texts(n, "p"))
                               for n in numbered(r"ppt/slides/slide\d+\.xml"))
        shared = texts("xl/sharedStrings.xml", "si") if "xl/sharedStrings.xml" in names else []
        rows = []
        for name in numbered(r"xl/worksheets/sheet\d+\.xml"):
            root = ElementTree.fromstring(read_member(z, name, budget))
            for row in (e for e in root.iter() if e.tag.endswith("}row")):
                cells = []
                for cell in row:
                    value = "".join(e.text or "" for e in cell.iter()
                                    if e.tag.endswith(("}v", "}t")))
                    if cell.get("t") == "s" and value.isdigit() and int(value) < len(shared):
                        value = shared[int(value)]
                    cells.append(value)
                rows.append(" | ".join(cells))
        return "\n".join(rows)


def document_text(name, data, limit=None):
    limit = limit or DOC_LIMIT
    ext = name.lower().rsplit(".", 1)[-1]
    try:
        if ext == "pdf":
            from pypdf import PdfReader
            text = ""
            for page in PdfReader(io.BytesIO(data)).pages:
                text += (page.extract_text() or "") + "\n"
                if len(text) > limit:
                    break
        elif ext in ("docx", "xlsx", "pptx"):
            text = office_text(data, ext)
        else:
            if b"\x00" in data[:4000]:
                raise BotError("Такой формат читать не умею. Могу: PDF, DOCX, XLSX, PPTX и текстовые файлы.")
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1251", errors="replace")
    except BotError:
        raise
    except Exception as e:
        log.warning("Документ не прочитан: %s", e)
        raise BotError("Не смог открыть файл. Возможно, он повреждён или защищён паролем.")
    text = text.strip()
    if not text:
        raise BotError("В файле не нашёл текста (если это скан, пришли страницу фотографией).")
    if len(text) > limit:
        text = text[:limit] + "\n[дальше обрезано: файл слишком длинный]"
    return text


def draw_enabled():
    return bool(CF_ACCOUNT_ID and CF_API_TOKEN)


def draw(who, prompt):
    """Рисунок чёрным карандашом на белом фоне. Возвращает JPEG."""
    prompt = prompt.strip()[:600]
    if not prompt:
        raise BotError("Что нарисовать? Например: нарисуй кота на велосипеде")
    if not draw_enabled():
        raise BotError("Рисование пока не настроено.")
    usage("draw")
    with draw_lock:
        if time.time() - last_draw.get(who, 0) < 15:
            raise BotError("Не так быстро, подожди несколько секунд.")
        last_draw[who] = time.time()
    english = chat(TEXT_MODEL, [{"role": "user", "content":
        "Translate this picture description into English. Reply with the description only, "
        f"make it safe for all ages:\n{prompt}"}])
    r = requests.post(
        f"{CF_BASE}/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell",
        headers={"Authorization": f"Bearer {CF_API_TOKEN}"}, timeout=90,
        json={"prompt": "black graphite pencil drawing, hand-drawn sketch on plain pure white paper, "
                        f"monochrome, no color, no text. Subject: {english[:800]}", "steps": 4})
    if not r.ok:
        log.error("Cloudflare: %s %s", r.status_code, r.text[:500])
        last_draw.pop(who, None)  # неудачная попытка не должна заставлять ждать
        if r.status_code == 429:
            raise BotError("Карандаши на сегодня кончились, попробуй завтра.")
        raise BotError(f"Карандаш сломался (код {r.status_code}). Попробуй позже.")
    if r.headers.get("Content-Type", "").startswith("image/"):
        image = r.content
    else:
        image = base64.b64decode(r.json()["result"]["image"])
    # принудительно делаем чёрно-белым и отбеливаем фон
    return convert_image(image, "format=gray,format=rgb24,curves=all='0/0 0.7/0.8 0.86/1 1/1'")
