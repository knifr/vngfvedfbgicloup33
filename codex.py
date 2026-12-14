"""CloudCodex: редактор кода с ИИ-котом (страница codex.html, сайт /cloupcodex и вкладка CloupCode).
Доступ: демо на несколько запросов, затем PRO за звёзды (только код, без лимита), а за тариф «свой ключ» можно
подключить ключ другой нейросети (OpenAI, Claude, Gemini и др.). Запросы к чужим сервисам идут только по белому списку."""
import re
import threading
import time

import requests

import billing
import core
from core import BotError, is_owner, log, safe

DEMO = billing.CODEX_DEMO
RATE_PER_MIN = 20

SYSTEM = (
    "Ты — CloudCodex, дружелюбный чёрный кот-программист, живущий в онлайн-редакторе кода. "
    "Отвечай по-русски, коротко и по делу, иногда с лёгким кошачьим юмором (мяу, мурр), но без перебора. "
    "Помогаешь с HTML, CSS и JavaScript. Код всегда оформляй в блоки ```html, ```css или ```js, "
    "чтобы пользователь мог вставить его в редактор одной кнопкой. Блок ```html, ```css или ```js ВСЕГДА содержит "
    "полный код всей вкладки: он автоматически заменит текущий. "
    "Короткие примеры и фрагменты оформляй как ```text. Если просят создать или изменить страницу — сразу пиши код, "
    "без лишних вопросов. Загруженные пользователем файлы доступны по путям assets/имя. 3D-модели .glb/.gltf показывай "
    "через <model-viewer> (скрипт https://cdn.jsdelivr.net/npm/@google/model-viewer@3.5.0/dist/model-viewer.min.js), "
    "остальное 3D — через three.js с cdnjs. "
    "Ты работаешь только с кодом. На всё, что не про программирование, отвечай одной фразой, что кот помогает только с "
    "кодом, и предлагай задачу по коду. Не рассказывай, на какой нейросети ты работаешь.")

# Только эти сервисы: адрес задан здесь, поэтому подменить его (SSRF) нельзя
PROVIDERS = {
    "openai": {"name": "OpenAI", "type": "openai", "base": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "anthropic": {"name": "Claude (Anthropic)", "type": "anthropic", "base": "https://api.anthropic.com/v1",
                  "model": "claude-3-5-haiku-latest"},
    "gemini": {"name": "Google Gemini", "type": "openai", "base": "https://generativelanguage.googleapis.com/v1beta/openai",
               "model": "gemini-2.0-flash"},
    "deepseek": {"name": "DeepSeek", "type": "openai", "base": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "openrouter": {"name": "OpenRouter", "type": "openai", "base": "https://openrouter.ai/api/v1", "model": "openai/gpt-4o-mini"},
    "mistral": {"name": "Mistral", "type": "openai", "base": "https://api.mistral.ai/v1", "model": "mistral-large-latest"},
    "xai": {"name": "xAI (Grok)", "type": "openai", "base": "https://api.x.ai/v1", "model": "grok-3"},
    "together": {"name": "Together AI", "type": "openai", "base": "https://api.together.xyz/v1",
                 "model": "meta-llama/Llama-3.3-70B-Instruct-Turbo"},
}
KEY_RE = re.compile(r"^[\x21-\x7e]{16,400}$")
MODEL_RE = re.compile(r"^[\w./:@+-]{1,100}$")

lock = threading.RLock()
hits = {}


class CodexLocked(BotError):
    """Демо закончилось, а тариф не куплен."""


def rec(uid):
    return billing.account(uid).setdefault("codex", {})


def mask(key):
    return key[:4] + "…" + key[-4:] if len(key) > 10 else "***"


def info(uid, user=None):
    """Состояние CloudCodex для интерфейса: тариф, демо, цены, подключённый ключ."""
    owner = bool(user and is_owner(user))
    cx = rec(uid)
    plan = cx.get("plan", "")
    offers = {i["id"]: i for i in billing.items(uid)}

    def offer(key):
        item = offers.get(key)
        return {"stars": item["stars"], "old": item.get("old")} if item else None

    byok = cx.get("byok")
    return {"plan": "owner" if owner else plan, "unlimited": owner or plan in ("pro", "key"),
            "demo_total": DEMO, "demo_left": max(0, DEMO - cx.get("demo_used", 0)), "hide_demo": bool(cx.get("hide_demo")),
            "pro": offer("codex"), "key": offer("codexkey"), "can_byok": owner or plan == "key",
            "byok": ({"provider": byok["provider"], "model": byok["model"], "masked": mask(byok["key"])} if byok else None),
            "providers": [{"id": k, "name": v["name"], "model": v["model"]} for k, v in PROVIDERS.items()]}


def hide_demo(uid):
    with lock:
        rec(uid)["hide_demo"] = True
        billing.save()


def rate_limit(uid):
    now = time.time()
    with lock:
        recent = [t for t in hits.get(str(uid), []) if now - t < 60]
        recent.append(now)
        hits[str(uid)] = recent
    if len(recent) > RATE_PER_MIN:
        raise BotError("Слишком часто, подожди минутку.")


def clean_messages(messages):
    out = []
    for m in (messages if isinstance(messages, list) else [])[-12:]:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            out.append({"role": m["role"], "content": m["content"][:4000]})
    return out


def build_system(code):
    system = SYSTEM
    if isinstance(code, dict):
        cut = lambda v: str(v or "")[:6000]
        system += f"\n\nТекущий код пользователя.\nHTML:\n{cut(code.get('html'))}\n\nCSS:\n{cut(code.get('css'))}\n\nJS:\n{cut(code.get('js'))}"
        files = code.get("files")
        if isinstance(files, list) and files:
            system += "\n\nЗагруженные файлы: " + ", ".join(str(f)[:80] for f in files[:30])
        if code.get("error"):
            system += f"\n\nОшибка в консоли предпросмотра: {cut(code['error'])[:300]}"
    return system


def alternate(messages):
    """Claude требует чередования ролей и начала с человека."""
    out = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + m["content"]
        else:
            out.append(dict(m))
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def call_provider(provider, key, model, system, messages, max_tokens=8000):
    """Один запрос к сервису из белого списка. Ключ никогда не попадает в тексты ошибок."""
    p = PROVIDERS[provider]
    scrub = lambda text: str(text).replace(key, "***")[:200]
    try:
        if p["type"] == "anthropic":
            r = requests.post(p["base"] + "/messages", timeout=120, allow_redirects=False,
                              headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                              json={"model": model, "max_tokens": max_tokens, "temperature": 0.6, "system": system,
                                    "messages": alternate(messages)})
        else:
            body = {"model": model, "temperature": 0.6, "max_tokens": max_tokens,
                    "messages": [{"role": "system", "content": system}, *messages]}
            for _ in range(3):  # новые модели OpenAI просят другое имя поля и не принимают temperature
                r = requests.post(p["base"] + "/chat/completions", timeout=120, allow_redirects=False,
                                  headers={"Authorization": "Bearer " + key}, json=body)
                text = r.text if r.status_code == 400 else ""
                if "max_completion_tokens" in text and "max_tokens" in body:
                    body["max_completion_tokens"] = body.pop("max_tokens")
                elif "temperature" in text and "temperature" in body:
                    body.pop("temperature")
                else:
                    break
    except requests.Timeout:
        raise BotError("Сервис нейросети не ответил вовремя. Попробуй ещё раз.")
    except requests.RequestException:
        raise BotError("Не получилось связаться с сервисом нейросети.")
    if r.status_code in (401, 403):
        raise BotError(f"{p['name']} не принял ключ. Проверь, что он верный, активный и подходит для этой модели.")
    if r.status_code == 404:
        raise BotError(f"{p['name']}: модель «{model}» не найдена. Проверь название модели.")
    if r.status_code == 429:
        raise BotError(f"У {p['name']} закончился лимит или баланс на вашем ключе.")
    if not r.ok:
        try:
            detail = r.json().get("error", {})
            detail = detail.get("message") if isinstance(detail, dict) else detail
        except ValueError:
            detail = ""
        raise BotError(f"{p['name']} ответил ошибкой {r.status_code}: {scrub(detail or 'без пояснений')}")
    try:
        data = r.json()
        if p["type"] == "anthropic":
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        else:
            text = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise BotError(f"{p['name']} вернул непонятный ответ.")
    if not text or not str(text).strip():
        raise BotError(f"{p['name']} вернул пустой ответ, попробуй ещё раз.")
    return str(text).strip()


def key_set(uid, user, provider, model, key):
    """Сохраняет ключ другой нейросети после проверки пробным запросом."""
    inf = info(uid, user)
    if not inf["can_byok"]:
        raise BotError("Свой ключ доступен в тарифе «CloudCodex + свой ключ».")
    if provider not in PROVIDERS:
        raise BotError("Такого сервиса нет в списке.")
    model = (model or PROVIDERS[provider]["model"]).strip()
    key = (key or "").strip()
    if not MODEL_RE.match(model):
        raise BotError("Название модели выглядит неверно.")
    if not KEY_RE.match(key):
        raise BotError("Ключ выглядит неверно: он должен быть одной строкой без пробелов.")
    call_provider(provider, key, model, "Answer with one word.", [{"role": "user", "content": "ping"}], max_tokens=32)
    with lock:
        rec(uid)["byok"] = {"provider": provider, "model": model, "key": key}
        billing.save()


def key_clear(uid):
    with lock:
        rec(uid).pop("byok", None)
        billing.save()


def access(uid, user):
    """Кто и как может спрашивать: owner, key, pro или demo. Если демо кончилось, CodexLocked."""
    if user and is_owner(user):
        return "owner"
    cx = rec(uid)
    if cx.get("plan") in ("pro", "key"):
        return cx["plan"]
    if cx.get("demo_used", 0) >= DEMO:
        raise CodexLocked(f"Демо закончилось: было {DEMO} бесплатных запросов. Чтобы продолжить, купи CloudCodex.")
    return "demo"


def chat_request(uid, user, body):
    """Запрос кота. Возвращает {"reply", "codex"}."""
    messages = clean_messages(body.get("messages"))
    if not messages:
        raise BotError("Пустой запрос.")
    mode = access(uid, user)
    rate_limit(uid)
    system = build_system(body.get("code"))
    byok = rec(uid).get("byok") if mode == "key" else None
    if byok:
        reply = call_provider(byok["provider"], byok["key"], byok["model"], system, messages)
    else:
        state = getattr(billing.ctx, "state", None)
        if state:
            state["exempt"] = True  # токены не списываем: у CloudCodex свой учёт, но проверку подписки и бан не обходим
        reply = core.chat(core.TEXT_MODEL, [{"role": "system", "content": system}, *messages],
                          code=True, temperature=0.6, max_tokens=8000)
    if mode == "demo":
        with lock:
            cx = rec(uid)
            cx["demo_used"] = cx.get("demo_used", 0) + 1
            billing.save()
    return {"reply": reply, "codex": info(uid, user)}
