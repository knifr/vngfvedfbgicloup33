"""Команда Voice: бот присылает голосовое сообщение. Голоса только мужские."""
import asyncio
import json
import os
import re
import subprocess
import tempfile

import media
import pages
from core import BotError, log, safe, tg, tg_upload, usage

# Только мужские нейроголоса Microsoft Edge (бесплатно, без ключа). Женских в списке нет намеренно.
MALE_VOICES = {
    "ru": "ru-RU-DmitryNeural", "en": "en-US-GuyNeural", "uk": "uk-UA-OstapNeural",
    "de": "de-DE-ConradNeural", "fr": "fr-FR-HenriNeural", "es": "es-ES-AlvaroNeural",
    "it": "it-IT-DiegoNeural", "tr": "tr-TR-AhmetNeural", "kk": "kk-KZ-DauletNeural",
    "uz": "uz-UZ-SardorNeural", "zh": "zh-CN-YunxiNeural", "ja": "ja-JP-KeitaNeural",
}
# голос можно заменить в Render, но только на мужской из этого списка
VOICE_OVERRIDE = os.environ.get("VOICE_RU", "").strip()
MAX_CHARS = int(os.environ.get("VOICE_MAX_CHARS", "1200"))

# «voice привет», «войс привет», «озвучь привет» (в группе — после обращения к боту)
PHRASE = re.compile(r"^\s*(?:voice|войс|озвучь(?:\s+мне)?)(?![\w])[\s:,—-]*(.*)$", re.I | re.S)

# слово-настроение в начале: «/voice грустно ну вот и всё» -> (скорость, тон, громкость)
MOODS = {
    "весело": ("+14%", "+4Hz", "+0%"), "радостно": ("+14%", "+4Hz", "+0%"),
    "восторженно": ("+18%", "+6Hz", "+10%"), "грустно": ("-20%", "-6Hz", "-5%"),
    "печально": ("-20%", "-6Hz", "-5%"), "злобно": ("+6%", "-8Hz", "+15%"),
    "зло": ("+6%", "-8Hz", "+15%"), "спокойно": ("-8%", "-2Hz", "+0%"),
    "быстро": ("+30%", "+0Hz", "+0%"), "медленно": ("-30%", "+0Hz", "+0%"),
    "шёпотом": ("-15%", "-2Hz", "-45%"), "шепотом": ("-15%", "-2Hz", "-45%"),
    "громко": ("+0%", "+0Hz", "+35%"), "устало": ("-25%", "-8Hz", "-10%"),
}
USAGE = ("🎤 Напиши так: /voice текст — пришлю голосовое мужским голосом.\n"
         "Или ответь командой /voice на сообщение, которое надо озвучить.\n"
         "Настроение первым словом: весело, грустно, зло, спокойно, быстро, медленно, шёпотом, громко.")


def pick_language(chat_id, text):
    chosen = pages.chat_language(chat_id)
    if chosen in MALE_VOICES:
        return chosen
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    if re.search(r"[іїєґІЇЄҐ]", text):
        return "uk"
    if re.search(r"[а-яёА-ЯЁ]", text):
        return "ru"
    return "en"


def voice_name(lang):
    if lang == "ru" and VOICE_OVERRIDE in MALE_VOICES.values():
        return VOICE_OVERRIDE
    return MALE_VOICES.get(lang, MALE_VOICES["ru"])


def clean_text(text):
    """Без ссылок, разметки и лишних пробелов: так речь звучит естественнее."""
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[`*_~#>|]+", " ", text)
    return " ".join(text.split())


def prosody(text):
    """Скорость, тон и громкость. Настроение словом или по тексту: «!», «?», «...», КАПС."""
    words = text.split(None, 1)
    if words and words[0].lower().strip(",:.!") in MOODS:
        return MOODS[words[0].lower().strip(",:.!")], (words[1] if len(words) > 1 else "")
    rate, pitch, volume = 0, 0, 0
    if "!" in text:
        rate, pitch = rate + 8, pitch + 2
    if "?" in text:
        pitch += 2
    if text.rstrip().endswith(("...", "…")):
        rate, pitch = rate - 12, pitch - 3
    letters = [c for c in text if c.isalpha()]
    if len(letters) > 6 and sum(c.isupper() for c in letters) / len(letters) > 0.6:
        volume, rate = volume + 25, rate + 6
    return (f"{rate:+d}%", f"{pitch:+d}Hz", f"{volume:+d}%"), text


def synthesize(text, lang, settings):
    """mp3 из текста. Нужна библиотека edge-tts (есть в requirements.txt)."""
    usage("voice")
    try:
        import edge_tts
    except ImportError:
        raise BotError("Голос не подключён: на сервере нет библиотеки edge-tts.")
    rate, pitch, volume = settings

    async def run(path):
        await edge_tts.Communicate(text, voice_name(lang), rate=rate, pitch=pitch,
                                   volume=volume).save(path)

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "voice.mp3")
        try:
            asyncio.run(run(path))
        except Exception as e:
            log.warning("Озвучка не получилась: %s", safe(e))
            raise BotError("Не смог озвучить. Попробуй чуть позже или другой текст.")
        if not os.path.exists(path) or os.path.getsize(path) < 500:
            raise BotError("Не смог озвучить этот текст.")
        with open(path, "rb") as f:
            return f.read()


def to_voice(mp3):
    """Telegram показывает «голосовое» только для ogg/opus."""
    with tempfile.TemporaryDirectory() as folder:
        source, result = os.path.join(folder, "in.mp3"), os.path.join(folder, "out.ogg")
        with open(source, "wb") as f:
            f.write(mp3)
        subprocess.run([media.ffmpeg_path(), "-v", "error", "-y", "-i", source, "-vn", "-ac", "1",
                        "-ar", "48000", "-c:a", "libopus", "-b:a", "40k", result],
                       capture_output=True, timeout=90)
        if not os.path.exists(result):
            raise BotError("Не смог подготовить голосовое.")
        with open(result, "rb") as f:
            return f.read()


def prepare(chat_id, raw):
    """(mp3, обрезано ли) из сырого текста команды."""
    settings, text = prosody(clean_text(raw))
    text = clean_text(text)
    if not text:
        raise BotError(USAGE)
    cut = len(text) > MAX_CHARS
    if cut:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0]
    return synthesize(text, pick_language(chat_id, text), settings), cut


def source_text(msg, argument):
    """Что озвучивать: текст после команды или сообщение, на которое ответили."""
    if argument.strip():
        return argument
    quoted = msg.get("reply_to_message") or {}
    return quoted.get("text") or quoted.get("caption") or ""


def run(chat_id, msg, argument):
    """Присылает голосовое. Возвращает "" (всё уже отправлено) или подсказку."""
    raw = source_text(msg, argument)
    if not raw.strip():
        return USAGE
    try:
        tg("sendChatAction", chat_id=chat_id, action="record_voice")
    except Exception:
        pass
    mp3, cut = prepare(chat_id, raw)
    ogg = to_voice(mp3)
    data = {"chat_id": chat_id, "reply_parameters": json.dumps(
        {"message_id": msg.get("message_id", 0), "allow_sending_without_reply": True})}
    if cut:
        data["caption"] = f"Озвучил первые {MAX_CHARS} символов."
    tg_upload("sendVoice", data, {"voice": ("voice.ogg", ogg, "audio/ogg")})
    return ""


def for_app(chat_id, argument):
    """Ответ для мини-приложения: mp3 играет браузер (ogg на iPhone не умеет)."""
    import base64
    if not argument.strip():
        return {"reply": USAGE}
    mp3, cut = prepare(chat_id, argument)
    return {"reply": "🎤" + (f" Озвучил первые {MAX_CHARS} символов." if cut else ""),
            "audio": base64.b64encode(mp3).decode()}
