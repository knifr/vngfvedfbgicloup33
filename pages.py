"""Выбор языка и открытие HTML-страниц."""
import collections
import html
import json
import re
import secrets

from core import PUBLIC_URL, state, tg, tg_upload, update_chat

# ---------- язык
LANGUAGES = {
    "ru": ("русский", r"русск|russian"), "en": ("английский", r"англи|english"),
    "tt": ("татарский", r"татар|tatar"), "chm": ("марийский", r"марийск|mari"),
    "uk": ("украинский", r"украин|ukrain"), "de": ("немецкий", r"немец|german|deutsch"),
    "fr": ("французский", r"француз|french"), "es": ("испанский", r"испан|spanish"),
    "it": ("итальянский", r"итальян|italian"), "tr": ("турецкий", r"турец|turkish"),
    "kk": ("казахский", r"казах|kazakh"), "uz": ("узбекский", r"узбек|uzbek"),
    "zh": ("китайский", r"китай|chinese"), "ja": ("японский", r"япон|japanese"),
}
# «говори на английском», «отвечай по-татарски», «speak English»; разовые «напиши на …» не считаются
LANG_REQUEST = re.compile(
    r"(?:(?<!\w)(?:говори|отвечай|общайся|разговаривай)(?:\s+(?:со\s+мной|мне|теперь|только|всегда))*"
    r"\s+(?:на\s+|по[-\s])|(?<!\w)(?:speak|talk|reply|answer)(?:\s+to\s+me)?(?:\s+in)?\s+)"
    r"([\w-]+)(?:\s+(?:языке|please|пожалуйста))*\s*[.!)]*$", re.I)
AUTO_REQUEST = re.compile(r"(?<!\w)(?:говори|отвечай)\s+на\s+(?:любом|разных|моём|моем)(?:\s+язык\w*)?\s*[.!)]*$", re.I)


def find_language(word):
    word = word.strip().lower()
    if word in LANGUAGES:
        return word
    return next((code for code, (_, pattern) in LANGUAGES.items() if re.match(pattern, word)), None)


def detect_request(chat_id, text):
    """Запоминает язык, если пользователь попросил на нём говорить."""
    if len(text) > 80:
        return
    if AUTO_REQUEST.search(text):
        update_chat(chat_id, lang=None)
        return
    found = LANG_REQUEST.search(text)
    code = found and find_language(found[1])
    if code:
        update_chat(chat_id, lang=code)


def chat_language(chat_id):
    return state["chats"].get(str(chat_id), {}).get("lang") or "auto"


def language_rule(chat_id):
    code = chat_language(chat_id)
    if code in LANGUAGES:
        return (f" Язык общения в этом чате: {LANGUAGES[code][0]}. Отвечай на нём, на каком бы языке "
                "ни писали, пока не попросят другой.")
    return (" Сам определяй язык последнего сообщения пользователя (не по служебным пометкам и не по "
            "старой переписке) и отвечай на том же языке. Если просят ответить на другом языке, "
            "отвечай на нём. Характер сохраняй на любом языке.")


def language_command(chat_id, argument):
    if argument.lower() in ("auto", "авто"):
        update_chat(chat_id, lang=None)
        return "Буду отвечать на языке сообщения."
    code = find_language(argument) if argument else None
    if code:
        update_chat(chat_id, lang=code)
        return f"Язык: {LANGUAGES[code][0]}. /lang auto — снова определять самому."
    current = chat_language(chat_id)
    shown = LANGUAGES[current][0] if current in LANGUAGES else "определяю сам"
    codes = ", ".join(f"{c} — {n}" for c, (n, _) in LANGUAGES.items())
    return f"Сейчас: {shown}.\nВыбрать: /lang en или /lang auto\n{codes}"


# ---------- HTML-страницы
PAGE_LIMIT = 500 * 1024
pages = collections.OrderedDict()  # ключ -> код страницы (живут до перезапуска)
FENCE = re.compile(r"```[ \t]*(?:html?)[ \t]*\n(.*?)(?:```|\Z)", re.I | re.S)
BARE = re.compile(r"<!doctype html.*?(?:</html>|\Z)|<html[\s>].*?</html>", re.I | re.S)


def extract(reply):
    """(текст без кода, код страницы или None)."""
    found = FENCE.search(reply)
    if found:
        code = found[1]
    else:
        found = BARE.search(reply)
        code = found[0] if found else ""
    code = code.strip()
    if not code or "<" not in code:
        return reply, None
    text = (reply[:found.start()] + reply[found.end():]).replace("```", "").strip()
    return text, code


def publish(code):
    key = secrets.token_urlsafe(16)
    pages[key] = code
    while len(pages) > 60:
        pages.popitem(last=False)
    return key


def viewer(key):
    """Страница-обёртка: код пользователя работает в изолированной рамке без доступа к боту."""
    code = pages.get(key)
    if code is None:
        return None
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="referrer" content="no-referrer"><title>Просмотр файла</title>'
            # убираем из адреса служебные данные Telegram до загрузки чужого кода
            '<script>history.replaceState(null,"",location.pathname)</script>'
            '<style>html,body{margin:0;height:100%}body{display:flex;flex-direction:column;background:#000}'
            'div{color:#999;font:12px system-ui;padding:6px 10px}'
            'iframe{flex:1;border:0;background:#fff;width:100%}</style></head><body>'
            '<div>Пользовательская страница. Не вводите здесь пароли.</div>'
            '<iframe sandbox="allow-scripts allow-modals" title="Страница" '
            f'srcdoc="{html.escape(code, quote=True)}"></iframe></body></html>')


def game_page(code, title="Ивент"):
    """Страница для HTML-игры из ивента: та же изоляция, но можно формы и захват курсора."""
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
            '<meta name="referrer" content="no-referrer">'
            f'<title>{html.escape(title)}</title>'
            '<script>history.replaceState(null,"",location.pathname)</script>'
            '<style>html,body{margin:0;height:100%;background:#000}'
            'iframe{border:0;background:#fff;width:100%;height:100%;display:block}</style></head><body>'
            '<iframe sandbox="allow-scripts allow-modals allow-forms allow-pointer-lock" title="Игра" '
            f'srcdoc="{html.escape(code, quote=True)}"></iframe></body></html>')


def send_page(chat_id, msg, code, name="page.html"):
    """Скидывает код и кнопку «Открыть файл»."""
    url = f"{PUBLIC_URL}/view/{publish(code)}"
    # web_app-кнопки Telegram разрешает только в личке, в группе открываем в браузере
    kind = {"web_app": {"url": url}} if msg["chat"]["type"] == "private" else {"url": url}
    markup = {"inline_keyboard": [[{"text": "Открыть файл", **kind}]]}
    shown = f'<pre><code class="language-html">{html.escape(code)}</code></pre>'
    if len(code.encode("utf-16-le")) // 2 <= 3800:
        tg("sendMessage", chat_id=chat_id, text=shown, parse_mode="HTML", reply_markup=markup)
    else:
        tg_upload("sendDocument", {"chat_id": chat_id, "caption": "Код целиком в файле",
                                   "reply_markup": json.dumps(markup)},
                  {"document": (name, code.encode(), "text/html")})
