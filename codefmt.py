"""Кодинг: распознавание просьб о коде, строгие правила для ИИ и аккуратная отправка кода в Telegram."""
import html
import json
import re

from core import log, safe, send, tg, tg_upload

# просьба связана с программированием
CODE_REQUEST = re.compile(
    r"```|(?<!\w)(?:код|кода|коде|кодом|скрипт\w*|функци[яюие]|программир\w+|алгоритм\w*|"
    r"баг\w*|дебаг\w*|рефактор\w*|компил\w+|синтаксическ\w+|traceback|exception|stack\s*trace|"
    r"python|питон\w*|javascript|js|typescript|node\.?js|react|vue|html|css|sql|json|yaml|bash|powershell|"
    r"java|kotlin|swift|golang|rust|php|c\+\+|c#|csharp|lua|unity|django|flask|fastapi|api|апи|"
    r"regex|регулярк\w*|регулярн\w+\s+выражени\w+|git|github|docker|linux|терминал\w*|библиотек\w+|"
    r"переменн\w+|парсер\w*|парсинг\w*|телеграм[\s-]*бот|"
    r"напиши\s+(?:мне\s+)?(?:бота|игру|сайт|приложение|скрипт|программу|калькулятор|парсер)|"
    r"сделай\s+(?:мне\s+)?(?:бота|игру|сайт|приложение|скрипт|парсер|калькулятор)|"
    r"исправь\s+(?:код|скрипт|функци\w+|ошибку|баг)|пофикси|почини\s+(?:код|скрипт|бота))(?!\w)", re.I)

CODE_RULE = (
    " РЕЖИМ ПРОГРАММИСТА: сейчас просят код или помощь с программированием. Для этого ответа забудь про "
    "«одну-две фразы» и про короткие реплики: работай как сильный старший разработчик. "
    "1) Сначала про себя пойми задачу и крайние случаи (пустой ввод, ошибки сети и файлов, большие данные, "
    "юникод, разные ОС), потом пиши. 2) Давай полностью рабочий код, который запускается как есть: все "
    "импорты, точка входа, без заглушек «...», без «остальное допиши сам» и без выдуманных функций и "
    "библиотек. Если не уверен в API, выбери проверенный способ из стандартной библиотеки. "
    "3) Каждый блок кода оформляй тройными кавычками с названием языка, например ```python. "
    "4) Пиши чисто и по-современному: понятные имена, мелкие функции, обработка ошибок там, где она "
    "реально нужна, без лишней сложности. Комментарии только по делу. "
    "5) Когда чинишь чужой код: найди настоящую причину, объясни её одним-тремя предложениями и покажи "
    "исправленную версию целиком (или точное место замены, если код длинный). Не переписывай то, что "
    "работает. 6) После кода коротко (1–4 строки): как запустить, что установить и на что обратить "
    "внимание. Если в задаче есть неоднозначность, выбери разумный вариант и скажи об этом, а не задавай "
    "вопросы. 7) Не выдавай непроверенное за проверенное: если что-то не можешь проверить, скажи. "
    "8) Если просят сайт, игру или страницу, это один законченный HTML-файл со стилями и скриптами внутри "
    "в блоке ```html. Безопасность: никаких секретов в коде, параметризованные SQL-запросы, "
    "без eval на пользовательском вводе."
)


def is_code_request(text):
    return bool(text and CODE_REQUEST.search(text))


EXTENSIONS = {
    "python": "py", "py": "py", "javascript": "js", "js": "js", "node": "js", "typescript": "ts", "ts": "ts",
    "tsx": "tsx", "jsx": "jsx", "html": "html", "css": "css", "bash": "sh", "sh": "sh", "shell": "sh",
    "powershell": "ps1", "java": "java", "kotlin": "kt", "swift": "swift", "c": "c", "cpp": "cpp",
    "c++": "cpp", "csharp": "cs", "cs": "cs", "c#": "cs", "go": "go", "golang": "go", "rust": "rs",
    "php": "php", "sql": "sql", "json": "json", "yaml": "yml", "yml": "yml", "lua": "lua", "ruby": "rb",
    "dockerfile": "Dockerfile", "toml": "toml", "xml": "xml", "markdown": "md", "md": "md",
}
FENCE = re.compile(r"```[ \t]*([\w+#.-]*)[ \t]*\n?(.*?)(?:```|\Z)", re.S)
INLINE = re.compile(r"`([^`\n]{1,200})`")
CHUNK = 3400          # безопасная длина одного сообщения в HTML
FILE_THRESHOLD = 7000  # столько символов кода и больше: присылаем файлом


def split_parts(text):
    """[('text', строка) | ('code', язык, код)] по порядку."""
    parts, last = [], 0
    for found in FENCE.finditer(text):
        if found.start() > last:
            parts.append(("text", text[last:found.start()]))
        code = found[2].strip("\n")
        if code.strip():
            parts.append(("code", found[1].lower().strip(), code))
        last = found.end()
    if last < len(text):
        parts.append(("text", text[last:]))
    return [p for p in parts if p[1].strip() or p[0] == "code"]


def render_text(piece):
    return INLINE.sub(lambda m: f"<code>{html.escape(m[1])}</code>", html.escape(piece))


def render_code(lang, code):
    name = re.sub(r"[^\w+#-]", "", lang)
    attr = f' class="language-{name}"' if name else ""
    return f"<pre><code{attr}>{html.escape(code)}</code></pre>"


def pieces_for(part):
    """Куски части не длиннее CHUNK в готовом HTML."""
    if part[0] == "text":
        out, current = [], ""
        for line in part[1].split("\n"):
            while len(line) > CHUNK:  # одна очень длинная строка
                out.append(line[:CHUNK])
                line = line[CHUNK:]
            if len(current) + len(line) + 1 > CHUNK:
                out.append(current)
                current = ""
            current += line + "\n"
        out.append(current)
        return [render_text(p.strip("\n")) for p in out if p.strip()]
    _, lang, code = part
    out, current = [], ""
    for line in code.split("\n"):
        while len(line) > CHUNK - 200:
            out.append(line[:CHUNK - 200])
            line = line[CHUNK - 200:]
        if len(current) + len(line) + 1 > CHUNK - 200:
            out.append(current)
            current = ""
        current += line + "\n"
    out.append(current)
    return [render_code(lang, p.rstrip("\n")) for p in out if p.strip()]


def messages(text):
    """Готовые HTML-сообщения: куски склеиваются, пока помещаются."""
    ready, current = [], ""
    for part in split_parts(text):
        for piece in pieces_for(part):
            if current and len(current) + len(piece) + 2 > CHUNK + 200:
                ready.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        ready.append(current)
    return ready


def code_size(parts):
    return sum(len(p[2]) for p in parts if p[0] == "code")


def file_name(lang, number, total):
    ext = EXTENSIONS.get(lang, "txt")
    base = "Dockerfile" if ext == "Dockerfile" else f"code{'' if total == 1 else number}.{ext}"
    return base


def send_reply(chat_id, text, reply_to=None):
    """Отправка ответа. Код: подсветка синтаксиса, очень длинный — файлом. Обычный текст — как раньше."""
    if "```" not in text:
        return send(chat_id, text, reply_to)
    parts = split_parts(text)
    if not any(p[0] == "code" for p in parts):
        return send(chat_id, text.replace("```", ""), reply_to)
    try:
        extra = {}
        if reply_to:
            extra["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if code_size(parts) >= FILE_THRESHOLD:
            codes = [p for p in parts if p[0] == "code"]
            talk = "\n\n".join(p[1].strip() for p in parts if p[0] == "text" and p[1].strip())
            note = (talk + "\n\n" if talk else "") + "Код длинный, поэтому прикладываю файлом 👇"
            for chunk in messages(note.replace("```", "")):
                tg("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML", **extra)
                extra = {}
            for number, (_, lang, code) in enumerate(codes, 1):
                tg_upload("sendDocument", {"chat_id": chat_id},
                          {"document": (file_name(lang, number, len(codes)), code.encode(), "text/plain")})
            return
        for chunk in messages(text):
            tg("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML",
               disable_web_page_preview=True, **extra)
            extra = {}
    except Exception as e:
        log.warning("Код отправлен без оформления: %s", safe(e))
        send(chat_id, text, reply_to)
