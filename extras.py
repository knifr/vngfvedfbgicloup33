"""Музыка, дни рождения и оформление разбора чата."""
import asyncio
import collections
import html
import os
import re
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests

import media
import music
from core import (AUDD_BASE, AUDD_TOKEN, OWNER_ID, TZ_OFFSET, BotError, log, log_lock, me, members, safe, send, state,
                  state_lock, download, tg, transcribe)

TZ = timezone(timedelta(hours=TZ_OFFSET))
ITUNES = os.environ.get("ITUNES_API", "https://itunes.apple.com/search")
MUSIC_COUNTRY = os.environ.get("MUSIC_COUNTRY", "us")
# постоянные даты: «Даня 05.12; Руслан 14.03»
ENV_BIRTHDAYS = os.environ.get("BIRTHDAYS", "")
BIRTHDAY_CHAT = os.environ.get("BIRTHDAY_CHAT_ID", "").strip()

# ---------- музыка
TRACK = re.compile(r"^\s*(?:\S+[\s,]+){0,2}?(?:(?:найди|скинь|кинь|поищи|включи)(?:\s+мне)?\s+"
                   r"(?:трек|песню|музыку)|/track(?:@\w+)?)(?!\w)(.*)", re.I | re.S)
# «найди …» без слова «трек»: музыка, только если такая действительно нашлась
LOOSE = re.compile(r"^\s*(?:\S+[\s,]+){0,2}?(?:найди|скинь|кинь)(?:те)?(?:\s+мне)?(?!\w)(.*)",
                   re.I | re.S)
NOT_MUSIC = re.compile(r"(?:информац|инфу|инфо(?!\w)|погод|ссылк|код|решени|ответ|ошибк|фото|картинк|"
                       r"видео|рецепт|перевод|файл|сайт|номер|адрес|цен[уы]|курс|новост|деньг|"
                       r"в\s+интернет|(?:что|кто|где|как|все)(?!\w))", re.I)
PICTURE = re.compile(r"^\s*(?:\S+[\s,]+){0,2}?(?:найди|скинь|кинь|покажи)(?:те)?(?:\s+мне)?\s+"
                     r"(?:картинк[уи]|картиночк[уи]|фотк[уи]|фото(?:графи[юи])?|пикчу)(?!\w)(.*)", re.I | re.S)
TRANSLIT = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя",
                    "a,b,v,g,d,e,zh,z,i,i,k,l,m,n,o,p,r,s,t,u,f,h,ts,ch,sh,sch,,i,,e,yu,ya".split(",")))
tracks = collections.defaultdict(lambda: collections.deque(maxlen=300))  # треки каждого чата
search_times = collections.deque(maxlen=18)  # у iTunes лимит около 20 запросов в минуту


def remember_track(chat_id, msg):
    audio = msg["audio"]
    title = " — ".join(x for x in (audio.get("performer"), audio.get("title")) if x)
    title = title or audio.get("file_name") or ""
    if title and all(t["file_id"] != audio["file_id"] for t in tracks[chat_id]):
        tracks[chat_id].append({"file_id": audio["file_id"], "title": title,
                                "search": f"{title} {audio.get('file_name', '')}".lower()})


def clean_query(query):
    query = query.strip(" :,.!?—-«»\"")[:150]
    if not query:
        raise BotError("Какой трек? Например: найди трек Кино Группа крови")
    return query


def search_music(query):
    """До трёх треков из каталога iTunes и ссылка на поиск в Яндекс Музыке."""
    if len(search_times) == search_times.maxlen and time.time() - search_times[0] < 60:
        raise BotError("Много запросов музыки, подожди минуту.")
    search_times.append(time.time())
    try:
        r = requests.get(ITUNES, timeout=20, params={
            "term": query, "media": "music", "entity": "song", "limit": 3, "country": MUSIC_COUNTRY})
        r.raise_for_status()
        results = [{"artist": x.get("artistName", ""), "title": x.get("trackName", ""),
                    "url": x["trackViewUrl"], "preview": x.get("previewUrl")}
                   for x in r.json()["results"] if x.get("trackViewUrl")]
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("Поиск музыки: %s", e)
        raise BotError("Поиск музыки сейчас не отвечает.")
    return results, "https://music.yandex.ru/search?text=" + requests.utils.quote(query)


def resend(chat_id, found):
    for track in found[-3:]:
        tg("sendAudio", chat_id=chat_id, audio=track["file_id"])
    return ""


def send_track(chat_id, msg, query, cover=None, tags=None):
    """Скидывает трек из чата, иначе скачивает аудио и присылает файлом. Если не вышло, даёт ссылки iTunes.

    tags = (название, исполнитель), если они уже известны."""
    query = clean_query(query)
    words = re.findall(r"\w+", query.lower())
    found = [t for t in tracks[chat_id] if words and all(w in t["search"] for w in words)]
    if found:
        return resend(chat_id, found)
    if music.send_found(chat_id, msg, query, cover, tags):
        return ""
    return show_tracks(chat_id, *search_music(query), query)


def show_tracks(chat_id, results, yandex, query):
    lines, buttons = [], []
    for number, item in enumerate(results, 1):
        lines.append(f"{number}. <b>{html.escape(item['artist'])}</b> — {html.escape(item['title'])}")
        row = [{"text": f"{number}. В iTunes", "url": item["url"]}]
        if item["preview"]:
            row.insert(0, {"text": f"▶ {number}. Отрывок", "url": item["preview"]})
        buttons.append(row)
    buttons.append([{"text": "Искать в Яндекс Музыке", "url": yandex}])
    if query:
        q = requests.utils.quote(query)
        buttons.append([
            {"text": "YouTube Music", "url": f"https://music.youtube.com/search?q={q}"},
            {"text": "Spotify", "url": f"https://open.spotify.com/search/{q}"}])
    text = ("🎵 " + "\n".join(lines) + "\n\n<i>Отрывки предоставлены iTunes</i>" if lines
            else "В каталоге не нашёл. Поищи по кнопкам ниже.")
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       reply_markup={"inline_keyboard": buttons})
    return ""


def picture_search(query):
    q = requests.utils.quote(query.strip(" :,.!?—-«»\"\n")[:150])
    return (f"https://yandex.ru/images/search?text={q}",
            f"https://www.google.com/search?tbm=isch&q={q}")


def picture_links(chat_id, msg, query):
    """Картинки из интернета: кнопки поиска."""
    name = query.strip(" :,.!?—-«»\"\n")[:150]
    yandex, google = picture_search(name)
    tg("sendMessage", chat_id=chat_id,
       text=f"🖼 Картинки по запросу «{name}» — по кнопкам. А «нарисуй {name}» — нарисую сам.",
       reply_parameters={"message_id": msg.get("message_id", 0), "allow_sending_without_reply": True},
       reply_markup={"inline_keyboard": [[{"text": "Яндекс Картинки", "url": yandex},
                                          {"text": "Google", "url": google}]]})
    return ""


def sound_words(text):
    """Слова латиницей, чтобы «макан» совпадал с «MACAN»."""
    latin = "".join(TRANSLIT.get(c, c) for c in text.lower().replace("ё", "е")).replace("c", "k")
    return [w for w in re.findall(r"[a-z0-9]+", latin) if len(w) > 1]


def hits(words, text):
    have = sound_words(text)
    return sum(any(h.startswith(w[:max(3, len(w) - 1)]) for h in have) for w in words)


def loose_words(query):
    query = query.strip(" :,.!?—-«»\"\n")[:150]
    words = sound_words(query)
    if not words or len(words) > 8 or NOT_MUSIC.match(query):
        return query, []
    return query, words


def search_loose(query):
    """(треки, ссылка), если по запросу нашлась музыка. Иначе None: это обычная просьба."""
    query, words = loose_words(query)
    if not words:
        return None
    try:
        results, yandex = search_music(query)
    except BotError:
        return None
    results = [r for r in results
               if 2 * hits(words, f"{r['artist']} {r['title']}") >= len(words)]
    return (results, yandex) if results else None


def find_loose(chat_id, msg, query):
    words = loose_words(query)[1]
    local = [t for t in tracks[chat_id] if words and hits(words, t["search"]) == len(words)]
    if local:
        return resend(chat_id, local)
    found = search_loose(query)
    if not found:
        return None
    top = found[0][0]
    if music.send_found(chat_id, msg, f"{top['artist']} - {top['title']}", tags=(top["title"], top["artist"])):
        return ""
    return show_tracks(chat_id, *found, loose_words(query)[0])


def spoken_search(chat_id, msg, speech):
    """Просьба о музыке, сказанная голосом. None, если просят не об этом."""
    wanted = TRACK.match(speech)
    if wanted and wanted[1].strip(" .,!?"):
        return send_track(chat_id, msg, wanted[1])
    wanted = LOOSE.match(speech)
    return find_loose(chat_id, msg, wanted[1]) if wanted else None


def ask_audd(clip):
    r = requests.post(AUDD_BASE, data={"api_token": AUDD_TOKEN},
                      files={"file": ("clip.wav", clip, "audio/wav")}, timeout=40)
    data = r.json()
    if data.get("status") != "success":
        raise RuntimeError(str(data.get("error"))[:300])
    return data.get("result")


def ask_shazam(clip):
    """Бесплатное распознавание через библиотеку shazamio (неофициальный доступ к Shazam)."""
    from shazamio import Shazam

    async def recognize_file(path):
        async with Shazam() as shazam:
            return await asyncio.wait_for(shazam.recognize(path), 40)

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "clip.wav")
        with open(path, "wb") as f:
            f.write(clip)
        track = (asyncio.run(recognize_file(path)) or {}).get("track") or {}
    images = track.get("images") or {}
    return {"artist": track.get("subtitle"), "title": track.get("title"), "song_link": track.get("url"),
            "cover": images.get("coverarthq") or images.get("coverart")}


def identify(clip):
    """Песня по звуку: словарь с artist и title или None."""
    failed = 0
    services = ([ask_audd] if AUDD_TOKEN else []) + [ask_shazam]
    for service in services:
        try:
            result = service(clip)
        except Exception as e:  # сторонняя библиотека может бросить что угодно
            log.warning("Распознавание песни (%s): %s", service.__name__, safe(e))
            failed += 1
            continue
        if result and result.get("artist") and result.get("title"):
            return result
    if failed == len(services):
        raise BotError("Узнать песню по звуку сейчас не получается.")
    return None


def recognize(chat_id, msg, source):
    """«Найди» на голосовое, музыку или видео."""
    if source.get("file_size", 0) > 20 * 1024 * 1024:
        raise BotError("Файл слишком большой, максимум 20 МБ.")
    tg("sendChatAction", chat_id=chat_id, action="typing")
    data = download(source["file_id"])
    clip = media.audio_clip(data)
    if not clip:
        raise BotError("Тут нет звука.")
    problem = ""
    try:
        song = identify(clip)
    except BotError as e:
        song, problem = None, str(e)
    if song:
        link = str(song.get("song_link") or "")
        extra = ({"reply_markup": {"inline_keyboard": [[{"text": "Где послушать", "url": link}]]}}
                 if link.startswith("https://") else {})
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", **extra,
           text=f"🎧 Это <b>{html.escape(song['artist'])}</b> — {html.escape(song['title'])}")
        return send_track(chat_id, msg, f"{song['artist']} {song['title']}",
                          cover=song.get("cover"), tags=(song["title"], song["artist"]))
    # может, название просто проговорили
    try:
        speech = transcribe(media.to_ogg(data))
    except BotError:
        speech = ""
    found = spoken_search(chat_id, msg, speech)
    if found is None and len(speech.split()) <= 8:
        found = find_loose(chat_id, msg, speech)
    if found is not None:
        return found
    return problem or ("Не узнал. Дай кусок погромче на 10–15 секунд или напиши: "
                       "найди исполнитель название.")


# ---------- дни рождения
SET_BIRTHDAY = re.compile(r"(?:мой|у\s+меня)\s+(?:день\s+рождения|др)(?!\w)\D{0,12}?(\d{1,2}\.\d{1,2})", re.I)
ASK_BIRTHDAY = re.compile(r"(?:сколько|когда).{0,40}?(?<!\w)(?:др|д/р|ден\w*\s+рождени\w*|днюх\w*)(?!\w)"
                          r"(.*)|(?:дни\s+рождения)\s*[?!.]*$", re.I | re.S)
announced = set()
announce_lock = threading.Lock()


def is_birthday(text):
    return bool(SET_BIRTHDAY.search(text) or ASK_BIRTHDAY.search(text))


def next_date(day, month, today):
    for year in (today.year, today.year + 1):
        try:
            result = date(year, month, day)
        except ValueError:
            if (day, month) != (29, 2):
                raise
            result = date(year, 3, 1)  # 29 февраля в обычный год
        if result >= today:
            return result


def parse_date(text):
    try:
        day, month = (int(x) for x in text.split("."))
        date(2028, month, day)  # високосный год: 29.02 допустимо
        return day, month
    except ValueError:
        raise BotError("Дата в формате ДД.ММ, например 05.12")


def chat_birthdays(chat_id):
    """[(имя, id пользователя или None, день, месяц)] для этого чата."""
    result = {}
    if str(chat_id) in (BIRTHDAY_CHAT, OWNER_ID):
        for part in re.split(r"[;,\n]", ENV_BIRTHDAYS):
            found = re.fullmatch(r"\s*(.+?)\s+(\d{1,2}\.\d{1,2})\s*", part)
            if found:
                try:
                    result[found[1].lower()] = (found[1], None, *parse_date(found[2]))
                except BotError:
                    log.warning("Неверная дата в BIRTHDAYS: %s", part)
    with state_lock:
        result.update(state["birthdays"].get(str(chat_id), {}))
    return list(result.values())


def days_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    return "дня" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "дней"


def describe(entry, today):
    name, _, day, month = entry
    left = (next_date(day, month, today) - today).days
    when = "сегодня! 🎉" if left == 0 else f"через {left} {days_word(left)}"
    return left, f"🎂 {name} — {day:02}.{month:02}, {when}"


def birthdays(chat_id, msg, command):
    """Ответ на запрос о днях рождения; None, если это обычный разговор."""
    text = msg.get("text", "")
    user = msg.get("from", {})
    own_name = user.get("first_name", "Участник")
    argument = text.partition(" ")[2].strip() if command else ""
    today = datetime.now(TZ).date()
    if command == "/delbday":
        key = (argument or own_name).lower()
        with state_lock:
            removed = state["birthdays"].get(str(chat_id), {}).pop(key, None)
        return "Удалил." if removed else "Такой записи нет (даты из настроек бота здесь не удаляются)."
    found = SET_BIRTHDAY.search(text)
    if command == "/bday" and argument:
        found = re.fullmatch(r"(?:(.*?)\s+)?(\d{1,2}\.\d{1,2})", argument)
        if not found:
            raise BotError("Напиши: /bday 05.12 или /bday Вася 14.03")
        other, value = found[1], found[2]
    elif found:
        other, value = None, found[1]
    if found:
        day, month = parse_date(value)
        name = (other or own_name)[:40]
        entry = (name, None if other else user.get("id"), day, month)
        with state_lock:
            saved = state["birthdays"].setdefault(str(chat_id), {})
            if len(saved) >= 100 and name.lower() not in saved:
                raise BotError("Слишком много дат в этом чате.")
            saved[name.lower()] = entry
        return "Запомнил.\n" + describe(entry, today)[1]
    entries = chat_birthdays(chat_id)
    asked = ASK_BIRTHDAY.search(text)
    about = (asked[1] or "") if asked else ""
    if re.search(r"(?<!\w)(?:мо[йеё]\w*|меня)(?!\w)", text, re.I):
        entries = [e for e in entries if e[1] == user.get("id") or e[0].lower() == own_name.lower()]
        if not entries:
            return "Не знаю твою дату. Напиши: мой день рождения 05.12"
    else:
        words = [w for w in re.findall(r"\w{3,}", about.lower()) if w not in ("клоп", "осталось")]
        # «у Васи», «у Руслана»: сравниваем без последней буквы имени
        named = [e for e in entries
                 if any(w.startswith(e[0].lower()[:max(3, len(e[0]) - 1)]) for w in words)]
        if words and not named and not command:
            return None  # вопрос про кого-то, кого нет в списке: пусть отвечает ИИ
        entries = named or entries
    if not entries:
        return "Пока не знаю ни одной даты. Напиши: мой день рождения 05.12"
    return "\n".join(line for _, line in sorted(describe(e, today) for e in entries))


def announce_birthdays(now=None):
    """Утром напоминает за 7, 3 и 1 день и поздравляет в сам день."""
    now = now or datetime.now(TZ)
    if not 9 <= now.hour < int(os.environ.get("BIRTHDAY_UNTIL", "12")):
        return
    with state_lock:
        chats = set(state["birthdays"])
    if ENV_BIRTHDAYS and BIRTHDAY_CHAT:
        chats.add(BIRTHDAY_CHAT)
    for chat_id in chats:
        for entry in chat_birthdays(int(chat_id)):
            left = (next_date(entry[2], entry[3], now.date()) - now.date()).days
            key = (chat_id, entry[0].lower(), now.date())
            with announce_lock:
                if left not in (0, 1, 3, 7) or key in announced:
                    continue
                announced.add(key)
            try:
                if left == 0:
                    send(int(chat_id), f"🎉🎂 {entry[0]}, с днём рождения! Счастья, здоровья и денег!")
                else:
                    send(int(chat_id), f"⏳ До дня рождения {entry[2]:02}.{entry[3]:02} ({entry[0]}) "
                                       f"осталось {left} {days_word(left)}.")
            except Exception as e:
                log.warning("Поздравление не отправлено: %s", safe(e))


# ---------- упоминания и красивый разбор
mentions = collections.defaultdict(collections.Counter)  # chat_id -> {кого: сколько раз}
replies = collections.defaultdict(collections.Counter)  # chat_id -> {(кто, кому): сколько}


def count_mentions(chat_id, msg, author):
    text = msg.get("text") or msg.get("caption") or ""
    encoded = text.encode("utf-16-le")  # Telegram считает позиции в UTF-16
    with log_lock:
        for e in msg.get("entities", []) + msg.get("caption_entities", []):
            if e["type"] == "mention":
                part = encoded[e["offset"] * 2:(e["offset"] + e["length"]) * 2]
                mentions[chat_id][part.decode("utf-16-le", "ignore").lstrip("@")] += 1
            elif e["type"] == "text_mention":
                mentions[chat_id][e["user"].get("first_name", "Участник")] += 1
        target = msg.get("reply_to_message", {}).get("from", {})
        if target and target.get("id") not in (msg.get("from", {}).get("id"), me.get("id")):
            replies[chat_id][(author, target.get("first_name", "Участник"))] += 1


def report_header(chat_id):
    with log_lock:
        people = sorted(members[chat_id].values(), key=lambda m: -m[1])[:5]
        called = mentions[chat_id].most_common(5)
        pairs = replies[chat_id].most_common(3)
    esc = html.escape
    parts = ["📊 <b>РАЗБОР ЧАТА</b>"]
    if people:
        medals = ["🥇", "🥈", "🥉", "▫️", "▫️"]
        parts.append("<b>Самые активные</b>\n" + "\n".join(
            f"{medal} {esc(name)} — <code>{count}</code>" for medal, (name, count) in zip(medals, people)))
    if called:
        parts.append("<b>Кого упоминали</b>\n" + "\n".join(
            f"💬 {esc(name)} — <code>{count}</code>" for name, count in called))
    if pairs:
        parts.append("<b>Кто кому отвечал</b>\n" + "\n".join(
            f"↪️ {esc(a)} → {esc(b)} — <code>{count}</code>" for (a, b), count in pairs))
    if len(parts) > 1:
        parts.append("<i>Цифры — с моего последнего запуска</i>")
    return "\n\n".join(parts)


def send_report(chat_id, summary, reply_to=None):
    chunks = [summary[i:i + 1500] for i in range(0, len(summary), 1500)]
    for number, chunk in enumerate(chunks):
        head = report_header(chat_id) + "\n\n<b>Что обсуждали</b>\n" if number == 0 else ""
        extra = {}
        if reply_to and number == 0:
            extra["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text=f"{head}<blockquote expandable>{html.escape(chunk)}</blockquote>", **extra)
