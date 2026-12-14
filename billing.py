"""Токены, VIP, тарифы и оплата звёздами Telegram (валюта XTR).

Как это работает:
- у каждого человека есть бесплатный дневной запас токенов (FREE_DAILY) и купленные токены, которые не сгорают;
- каждое действие стоит свою цену (COSTS). За один запрос берётся цена самого дорогого действия в нём;
- сначала тратится бесплатный запас, потом купленные; если запрос не удался, токены возвращаются;
- без лимита: владелец, FREE_USERS, VIP (выдаёт владелец или куплен на VIP_DAYS дней) и тариф «личный ключ»
  после того, как владелец подключил ключ;
- BILLING=off выключает всё. Балансы, платежи и ключи хранятся в BILLING_FILE.
"""
import html
import json
import math
import os
import re
import secrets
import threading
import time

import requests

import core
from core import DEVELOPER, TZ_OFFSET, BotError, is_owner, log, me, safe, tg

ENABLED = os.environ.get("BILLING", "on").strip().lower() not in ("off", "0", "no", "false", "выкл")
FREE_DAILY = int(os.environ.get("FREE_DAILY", "20"))
FREE_USERS = {x.strip() for x in os.environ.get("FREE_USERS", "").replace(";", ",").split(",") if x.strip()}
HERE = os.path.dirname(os.path.abspath(__file__))
# На бесплатном Render файл стирается при деплое: подключи Disk и укажи BILLING_FILE=/data/billing.json
BILLING_FILE = os.environ.get("BILLING_FILE", os.path.join(HERE, "billing.json"))

# что сколько стоит, в токенах
NAMES = {"chat": "Ответ в чате", "vision": "Разбор фото и видео", "code": "Код (CloupCode)", "look": "Камера",
         "stt": "Голосовое в текст", "voice": "Озвучка", "music": "Музыка", "draw": "Рисунок", "doc": "Переписать файл"}
DEFAULT_COSTS = {"chat": 1, "vision": 2, "code": 3, "look": 2, "stt": 1, "voice": 2, "music": 1, "draw": 5, "doc": 5}
COSTS = {k: max(0, int(os.environ.get(f"COST_{k.upper()}", v))) for k, v in DEFAULT_COSTS.items()}


def parse_packs(text):
    packs = []
    for part in text.split(","):
        stars, _, tokens = part.strip().partition(":")
        if stars.strip().isdigit() and tokens.strip().isdigit() and int(stars) > 0 and int(tokens) > 0:
            packs.append((int(stars), int(tokens)))
    return packs[:6]


PACKS = parse_packs(os.environ.get("STAR_PACKS", "50:100,150:350,500:1300")) or [(50, 100)]
VIP_STARS = int(os.environ.get("VIP_STARS", "1999"))      # 0 выключает тариф
VIP_DAYS = int(os.environ.get("VIP_DAYS", "182"))         # на сколько дней, по умолчанию полгода
KEY_STARS = int(os.environ.get("KEY_STARS", "3499"))      # 0 выключает тариф
CODEX_STARS = int(os.environ.get("CODEX_STARS", "1499"))          # CloudCodex PRO: только код, без лимита; 0 выключает
CODEX_KEY_STARS = int(os.environ.get("CODEX_KEY_STARS", "1999"))  # CloudCodex + свой ключ другой нейросети; 0 выключает
CODEX_DEMO = int(os.environ.get("CODEX_DEMO", "5"))               # сколько бесплатных запросов в демо
NOADS_STARS = int(os.environ.get("NOADS_STARS", "249"))   # отключить новости и рекламу навсегда; 0 выключает платный пакет

# Обязательная подписка на канал. Бот должен быть администратором канала, иначе Telegram не покажет подписчиков:
# тогда проверка пропускается (никого не блокируем), а в админке появится предупреждение.
REQUIRE_SUB = os.environ.get("REQUIRE_SUB", "on").strip().lower() not in ("off", "0", "no", "false", "выкл")
CHANNEL = os.environ.get("CHANNEL", "@cloupai").strip()
CHANNEL_URL = f"https://t.me/{CHANNEL.lstrip('@')}"
# Рефералка: награда пригласившему, когда приглашённый впервые реально воспользуется ботом
REF_REWARD = float(os.environ.get("REF_REWARD", "1.5"))
REF_MAX = int(os.environ.get("REF_MAX", "200"))  # сколько наград максимум на одного пригласившего

lock = threading.RLock()
sub_cache = {}
sub_state = {"error": ""}
data = {"users": {}, "payments": {}, "promos": {}}
attempts = {}
ctx = threading.local()


class OutOfTokens(BotError):
    pass


class NotSubscribed(BotError):
    pass


def num(x):
    """1.0 → «1», 1.5 → «1,5»."""
    x = round(float(x), 2)
    return str(int(x)) if x == int(x) else f"{x:g}".replace(".", ",")


def load():
    try:
        with open(BILLING_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        data["users"] = loaded.get("users", {})
        data["payments"] = loaded.get("payments", {})
        data["promos"] = loaded.get("promos", {})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("billing.json не прочитан: %s", safe(e))


def save():
    try:
        tmp = BILLING_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, BILLING_FILE)
    except Exception as e:
        log.warning("billing.json не записан: %s", safe(e))


def today():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + TZ_OFFSET * 3600))


def date_of(ts):
    return time.strftime("%d.%m.%Y", time.gmtime(ts + TZ_OFFSET * 3600))


def account(uid):
    with lock:
        rec = data["users"].setdefault(str(uid), {"paid": 0, "day": today(), "used": 0, "spent": 0, "stars": 0,
                                                  "name": "", "last": 0})
        if rec["day"] != today():
            rec["day"], rec["used"] = today(), 0
        return rec


def free_left(rec):
    return max(0, FREE_DAILY - rec["used"])


def vip_active(rec):
    return bool(rec.get("vip_forever") or rec.get("vip_until", 0) > time.time())


def key_of(rec):
    plan = rec.get("keyplan") or {}
    return plan.get("value") if plan.get("status") == "active" else None


def check_sub(uid, fresh=False):
    """True, если человек подписан на канал. Если проверить нельзя, считаем, что подписан."""
    if not REQUIRE_SUB:
        return True
    hit = sub_cache.get(str(uid))
    if hit and not fresh and time.time() - hit < 600:
        return True
    try:
        member = tg("getChatMember", chat_id=CHANNEL, user_id=int(uid))
    except Exception as e:
        sub_state["error"] = safe(e)
        log.warning("Подписку на %s проверить не вышло: %s", CHANNEL, safe(e))
        return True
    sub_state["error"] = ""
    status = member.get("status")
    ok = status in ("creator", "administrator", "member") or (status == "restricted" and bool(member.get("is_member")))
    if ok:
        sub_cache[str(uid)] = time.time()
    else:
        sub_cache.pop(str(uid), None)
    return ok


def gate_applies(uid, user=None):
    return REQUIRE_SUB and str(uid) not in FREE_USERS and not (user and is_owner(user))


def sub_info(uid, user=None):
    """Для приложения: нужна ли подписка и есть ли она."""
    required = gate_applies(uid, user)
    return {"required": required, "ok": (check_sub(uid) if required else True), "url": CHANNEL_URL}


def sub_text():
    return f"Чтобы пользоваться ботом, подпишись на канал {CHANNEL}. После подписки нажми «Я подписался»."


def sub_markup():
    return {"inline_keyboard": [[{"text": "📢 Подписаться", "url": CHANNEL_URL}],
                                [{"text": "✅ Я подписался", "callback_data": "sub:check"}]]}


def start_gate(chat_id, user):
    """После /start в личке: если нет подписки, сразу просим подписаться."""
    uid = user.get("id")
    if uid and gate_applies(uid, user) and not check_sub(uid, fresh=True):
        try:
            tg("sendMessage", chat_id=chat_id, text=sub_text(), reply_markup=sub_markup())
        except Exception as e:
            log.warning("Просьба подписаться не отправлена: %s", safe(e))


# ---- рефералы ----
def ref_link(uid):
    username = me.get("username")
    return f"https://t.me/{username}?start=ref_{uid}" if username else ""


def on_ref_start(user, ref_id, is_new):
    """/start ref_ID: запоминаем, кто пригласил. Награда придёт, когда человек начнёт пользоваться ботом."""
    uid = user.get("id")
    if not (uid and is_new and ref_id.isdigit()) or str(uid) == ref_id:
        return
    with lock:
        if str(uid) in data["users"] and data["users"][str(uid)].get("ref_by"):
            return
        known = ref_id in data["users"] or ref_id in core.state["chats"]
        if not known:
            return
        rec = account(uid)
        if rec.get("ref_by") or rec["spent"] or rec["paid"]:
            return
        rec["ref_by"] = ref_id
        rec["ref_at"] = int(time.time())
        save()


def reward_referrer(uid):
    """Приглашённый впервые воспользовался ботом: начисляем награду пригласившему (один раз)."""
    with lock:
        rec = data["users"].get(str(uid))
        ref = rec.get("ref_by") if rec else None
        if not ref or rec.get("ref_paid"):
            return
        rec["ref_paid"] = True
        rec["ref_paid_at"] = int(time.time())
        boss = account(ref)
        if boss.get("ref_count", 0) >= REF_MAX:
            save()
            return
        boss["paid"] += REF_REWARD
        boss["ref_count"] = boss.get("ref_count", 0) + 1
        boss["ref_earned"] = boss.get("ref_earned", 0) + REF_REWARD
        save()
        total = boss["paid"]

    def tell():
        try:
            tg("sendMessage", chat_id=int(ref),
               text=f"🎉 По твоей ссылке пришёл друг и начал пользоваться ботом: +{num(REF_REWARD)} токена. "
                    f"Теперь у тебя купленных: {num(total)}.")
        except Exception as e:
            log.warning("Награда за друга: не смог написать: %s", safe(e))
    threading.Thread(target=tell, daemon=True).start()


def referrals_of(uid, limit=50):
    """Кого пригласил человек: имя, когда пришёл и получил ли он награду за него."""
    with lock:
        rows = [{"name": rec.get("name") or "Без имени", "at": rec.get("ref_at", 0), "rewarded": bool(rec.get("ref_paid"))}
                for rec in data["users"].values() if rec.get("ref_by") == str(uid)]
    rows.sort(key=lambda r: -r["at"])
    return rows[:limit]


def ref_text(uid):
    rec = account(uid)
    link = ref_link(uid)
    friends = referrals_of(uid, 8)
    lines = "\n".join(f"{'✅' if f['rewarded'] else '⏳'} {f['name']}" for f in friends)
    return (f"Приглашай друзей: за каждого, кто перейдёт по твоей ссылке и начнёт пользоваться ботом, "
            f"ты получаешь {num(REF_REWARD)} токена.\n\nТвоя ссылка:\n{link}\n\n"
            f"Уже пришло: {rec.get('ref_count', 0)}, заработано: {num(rec.get('ref_earned', 0))} токенов."
            + (f"\n\nМои рефералы (✅ начал пользоваться, ⏳ ещё нет):\n{lines}" if lines else ""))


def exempt(uid, user=None):
    if (not ENABLED) or str(uid) in FREE_USERS or bool(user and is_owner(user)):
        return True
    rec = data["users"].get(str(uid))
    return bool(rec and (vip_active(rec) or key_of(rec)))


def plan_text(rec):
    parts = []
    if rec.get("vip_forever"):
        parts.append("VIP навсегда")
    elif rec.get("vip_until", 0) > time.time():
        parts.append("VIP до " + date_of(rec["vip_until"]))
    plan = rec.get("keyplan") or {}
    if plan.get("status") == "active":
        parts.append("личный ключ")
    elif plan.get("status") == "pending":
        parts.append("ключ на модерации")
    return ", ".join(parts)


def secret_keys():
    with lock:
        keys = [k for k in (key_of(r) for r in data["users"].values()) if k]
        keys += [r["codex"]["byok"]["key"] for r in data["users"].values()
                 if (r.get("codex") or {}).get("byok", {}).get("key")]
        return keys


def owners():
    return [int(x) for x in re.split(r"[,\s]+", core.OWNER_ID) if x.lstrip("-").isdigit()]


def notify_owners(text):
    for owner in owners():
        try:
            tg("sendMessage", chat_id=owner, text=text)
        except Exception as e:
            log.warning("Не смог написать владельцу: %s", safe(e))


# ---------- что можно купить ----------
def tokens_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} токен"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} токена"
    return f"{n} токенов"


def has_noads(uid):
    rec = data["users"].get(str(uid))
    return bool(rec and rec.get("noads"))


def price_for(uid, item):
    """Цена товара для человека: скидка по промокоду (процент или звёзды) на следующую покупку."""
    base = item["stars"]
    if item["id"] == "codexkey" and uid is not None and codex_plan(uid) == "pro":
        base = base - CODEX_STARS  # доплата: уже заплаченное за PRO засчитывается
    discount = (account(uid).get("discount") or {}) if uid is not None else {}
    if discount.get("percent"):
        base = math.ceil(base * (100 - discount["percent"]) / 100)
    elif discount.get("stars"):
        base = base - discount["stars"]
    return max(1, base)


def codex_plan(uid):
    """'' (демо), 'pro' или 'key'."""
    return ((data["users"].get(str(uid)) or {}).get("codex") or {}).get("plan", "")


def noads_price():
    return NOADS_STARS


def items(uid=None):
    out = [{"id": f"t{i}", "kind": "tokens", "stars": s, "tokens": t, "title": tokens_word(t),
            "note": "не сгорают"} for i, (s, t) in enumerate(PACKS)]
    if VIP_STARS > 0:
        months = max(1, round(VIP_DAYS / 30.4))
        out.append({"id": "vip", "kind": "vip", "stars": VIP_STARS, "tokens": 0,
                    "title": f"VIP на {months} мес.", "note": "токены без лимита"})
    if KEY_STARS > 0:
        out.append({"id": "key", "kind": "key", "stars": KEY_STARS, "tokens": 0,
                    "title": "Личный ключ", "note": "без лимита, свой ключ, подключается вручную"})
    if NOADS_STARS > 0 and not (uid is not None and has_noads(uid)):
        out.append({"id": "noads", "kind": "noads", "stars": noads_price(), "tokens": 0,
                    "title": "Без новостей и рекламы", "note": "навсегда"})
    plan = codex_plan(uid) if uid is not None else ""
    if CODEX_STARS > 0 and plan not in ("pro", "key"):
        out.append({"id": "codex", "kind": "codex", "stars": CODEX_STARS, "tokens": 0,
                    "title": "CloudCodex PRO", "note": "редактор кода с ИИ, без лимита"})
    if CODEX_KEY_STARS > 0 and plan != "key":
        out.append({"id": "codexkey", "kind": "codexkey", "stars": CODEX_KEY_STARS, "tokens": 0,
                    "title": "CloudCodex + свой ключ", "note": "без лимита, ключ другой нейросети"})
    if uid is not None:
        for item in out:
            price = price_for(uid, item)
            if price != item["stars"]:
                item["old"], item["stars"] = item["stars"], price
    return out


def pay_title(payment):
    kind = payment.get("kind", "tokens")
    if kind == "vip":
        return f"VIP на {max(1, round(VIP_DAYS / 30.4))} мес."
    if kind == "key":
        return "Личный ключ"
    if kind == "noads":
        return "Без новостей и рекламы"
    if kind == "codex":
        return "CloudCodex PRO"
    if kind == "codexkey":
        return "CloudCodex + свой ключ"
    return tokens_word(payment.get("tokens", 0))


def history_of(uid, limit=10):
    """Платежи одного человека, новые сверху."""
    with lock:
        mine = [(c, p) for c, p in data["payments"].items() if p["uid"] == str(uid)]
    mine.sort(key=lambda cp: -cp[1]["time"])
    return [{"charge": c, "stars": p["stars"], "kind": p.get("kind", "tokens"), "title": pay_title(p),
             "time": p["time"], "refunded": bool(p.get("refunded"))} for c, p in mine[:limit]]


def find_item(item_id):
    return next((i for i in items() if i["id"] == item_id), None)


def can_buy(uid, user=None):
    """Владельцу и людям из FREE_USERS платить незачем; VIP может продлить."""
    return ENABLED and str(uid) not in FREE_USERS and not (user and is_owner(user))


def summary(uid, user=None):
    """Для приложения: баланс, цены и что можно купить."""
    rec = account(uid)
    return {"enabled": ENABLED, "unlimited": exempt(uid, user), "can_buy": can_buy(uid, user),
            "paid": rec["paid"], "free_left": free_left(rec),
            "free_daily": FREE_DAILY, "plan": plan_text(rec),
            "key_status": (rec.get("keyplan") or {}).get("status", ""),
            "costs": [{"name": NAMES[k], "cost": COSTS[k]} for k in DEFAULT_COSTS], "packs": items(uid), "noads": has_noads(uid), "discount": discount_text(rec),
            "history": history_of(uid), "sub": sub_info(uid, user),
            "ref": {"link": ref_link(uid), "count": rec.get("ref_count", 0), "earned": rec.get("ref_earned", 0),
                    "reward": REF_REWARD, "list": referrals_of(uid)}}


# ---------- списание ----------
def begin(uid, user=None):
    rec = account(uid)
    if user:
        rec["name"] = (user.get("first_name") or "") + (f" @{user['username']}" if user.get("username") else "")
    rec["last"] = int(time.time())
    ctx.state = {"uid": str(uid), "exempt": exempt(uid, user), "gate": gate_applies(uid, user),
                 "charged": 0, "free": 0, "paid": 0}
    core.key_override.key = key_of(rec)  # тариф «личный ключ»: запросы идут на ключ человека


def end():
    ctx.state = None
    core.key_override.key = None


def kind_of(kind, info):
    if kind == "chat":
        if info.get("code"):
            return "code"
        if info.get("model") == core.VISION_MODEL:
            return "vision"
    return kind


def on_usage(kind, **info):
    """Вызывается перед каждым платным действием. Бросает OutOfTokens, если токенов не хватает."""
    state = getattr(ctx, "state", None)
    if not state:
        return
    if state.get("gate") and not check_sub(state["uid"]):  # без подписки на канал бот не работает
        raise NotSubscribed(sub_text())
    reward_referrer(state["uid"])
    if state["exempt"]:
        return
    name = kind_of(kind, info)
    extra = COSTS.get(name, 1) - state["charged"]
    if extra <= 0:
        return
    with lock:
        rec = account(state["uid"])
        have = free_left(rec) + rec["paid"]
        if have < extra:
            raise OutOfTokens(f"Токены закончились: для «{NAMES.get(name, name)}» нужно {COSTS.get(name, 1)}, "
                              f"у тебя {num(have)}. Бесплатные ({FREE_DAILY} в день) обновятся завтра, "
                              "а пока можно пополнить звёздами: /buy")
        from_free = min(extra, free_left(rec))
        from_paid = extra - from_free
        rec["used"] += from_free
        rec["paid"] -= from_paid
        rec["spent"] += extra
        state["charged"] += extra
        state["free"] += from_free
        state["paid"] += from_paid
        save()


def refund():
    """Запрос не удался: возвращаем всё, что взяли за него."""
    state = getattr(ctx, "state", None)
    if not state or not state["charged"]:
        return
    with lock:
        rec = account(state["uid"])
        rec["used"] = max(0, rec["used"] - state["free"])
        rec["paid"] += state["paid"]
        rec["spent"] = max(0, rec["spent"] - state["charged"])
        state.update(charged=0, free=0, paid=0)
        save()


def grant(uid, tokens):
    with lock:
        rec = account(uid)
        rec["paid"] = max(0, rec["paid"] + tokens)
        save()
        return rec["paid"]


def set_vip(uid, days=0, forever=False, off=False):
    """Выдаёт или снимает VIP. Возвращает текст статуса."""
    with lock:
        rec = account(uid)
        if off:
            rec["vip_forever"], rec["vip_until"] = False, 0
        elif forever:
            rec["vip_forever"] = True
        else:
            rec["vip_until"] = max(rec.get("vip_until", 0), time.time()) + days * 86400
        save()
        return plan_text(rec) or "без VIP"


# ---------- личный ключ ----------
def check_key(key):
    """Проверяет ключ запросом к ИИ-сервису."""
    if not re.fullmatch(r"[\w-]{20,200}", key):
        raise BotError("Это не похоже на ключ.")
    try:
        r = requests.get(f"{core.AI_BASE}/models", headers={"Authorization": f"Bearer {key}"}, timeout=20)
    except requests.RequestException:
        raise BotError("Не смог проверить ключ: нет связи с сервисом ИИ.")
    if r.status_code in (401, 403):
        raise BotError("Сервис ИИ не принял этот ключ.")
    if not r.ok:
        raise BotError(f"Сервис ИИ ответил кодом {r.status_code}, ключ не проверен.")


def connect_key(uid, key):
    """Владелец ставит ключ человеку из админки. Оплата тарифа не обязательна: можно и подарить."""
    key = key.strip()
    check_key(key)
    with lock:
        rec = account(uid)
        plan = rec.get("keyplan") or {}
        plan.update(status="active", value=key, connected=int(time.time()))
        rec["keyplan"] = plan
        save()
    try:
        tg("sendMessage", chat_id=int(uid), text="Ключ подключён. Теперь у тебя токены без лимита, "
           "запросы идут через твой ключ.")
    except Exception as e:
        log.warning("Не смог сообщить про ключ: %s", safe(e))


def remove_key(uid):
    """Отключает личный ключ человека. Звёзды не возвращаются, для этого есть /refund."""
    with lock:
        rec = account(uid)
        plan = rec.get("keyplan") or {}
        if plan.get("status") != "active":
            raise BotError("У этого человека нет подключённого ключа.")
        rec["keyplan"] = {"status": "removed", "charge": plan.get("charge")}
        save()


def reject_key(uid):
    with lock:
        plan = account(uid).get("keyplan") or {}
        charge = plan.get("charge")
        if plan.get("status") != "pending" or not charge:
            raise BotError("Нет заявки на ключ, которую можно отклонить.")
    text = refund_payment(charge)
    if text.startswith("Telegram не вернул"):
        raise BotError(text)
    try:
        tg("sendMessage", chat_id=int(uid), text="Заявку на ключ отклонили, звёзды возвращены.")
    except Exception as e:
        log.warning("Не смог сообщить про отказ: %s", safe(e))


# ---------- оплата звёздами ----------
def invoice_params(uid, item_id):
    item = find_item(item_id)
    if not item:
        raise BotError("Нет такого пакета.")
    if item["kind"] == "tokens":
        description = f"Пакет: {tokens_word(item['tokens'])} для бота. Не сгорают."
    elif item["kind"] == "vip":
        description = f"VIP на {VIP_DAYS} дней: токены без лимита."
    elif item["kind"] == "noads":
        description = "Новости и реклама отключаются навсегда. Платёж разовый."
    elif item["kind"] == "codex":
        description = "CloudCodex: редактор кода с ИИ-котом. Работает только с кодом, без лимита запросов. Платёж разовый."
    elif item["kind"] == "codexkey":
        description = "CloudCodex без лимита и с подключением ключа другой нейросети (OpenAI, Claude, Gemini и др.). Платёж разовый."
    else:
        description = "Без лимита токенов и с личным ключом. Ключ подключает администратор после проверки оплаты."
    return {"title": item["title"][:32], "description": description[:255], "payload": f"{item_id}:{uid}",
            "currency": "XTR", "prices": [{"label": item["title"][:32], "amount": price_for(uid, item)}]}


def check_can_buy(uid, item_id):
    """Не даём купить повторно то, что уже есть."""
    if item_id == "key":
        plan = (account(uid).get("keyplan") or {}).get("status")
        if plan in ("pending", "active"):
            raise BotError("Тариф с ключом у тебя уже оплачен." if plan == "active"
                           else "Твоя заявка на ключ уже на модерации, ожидай.")
    if item_id == "noads" and has_noads(uid):
        raise BotError("Новости и реклама у тебя уже отключены навсегда.")
    if item_id == "codex" and codex_plan(uid) in ("pro", "key"):
        raise BotError("CloudCodex PRO у тебя уже куплен.")
    if item_id == "codexkey" and codex_plan(uid) == "key":
        raise BotError("CloudCodex со своим ключом у тебя уже куплен.")


def invoice_link(uid, item_id):
    check_can_buy(uid, item_id)
    return tg("createInvoiceLink", **invoice_params(uid, item_id))


def send_invoice(chat_id, uid, item_id):
    check_can_buy(uid, item_id)
    tg("sendInvoice", chat_id=chat_id, **invoice_params(uid, item_id))


def packs_keyboard(uid=None):
    rows = []
    for item in items(uid):
        price = f"⭐ {item['stars']}" + (f" (было {item['old']})" if item.get("old") else "")
        label = f"{price} · {item['title']}" + ("" if item["kind"] == "tokens" else f" ({item['note']})")
        rows.append([{"text": label[:60], "callback_data": f"buy:{item['id']}"}])
    return {"inline_keyboard": rows}


def balance_text(uid, user=None):
    rec = account(uid)
    if exempt(uid, user) and not ENABLED:
        return "Токены сейчас выключены."
    if exempt(uid, user):
        return "У тебя без лимита" + (f" ({plan_text(rec)})" if plan_text(rec) else "") + "."
    costs = ", ".join(f"{NAMES[k].lower()} {COSTS[k]}" for k in DEFAULT_COSTS)
    extra = f"\nТариф: {plan_text(rec)}." if plan_text(rec) else ""
    return (f"Токены: {num(rec['paid'])} купленных + {free_left(rec)} из {FREE_DAILY} бесплатных на сегодня.{extra}\n"
            f"Цены: {costs}.\nПополнить звёздами: /buy")


def buy_text(chat_id, msg):
    """Меню пакетов. В группе платёж не открываем: зовём в личку."""
    user = msg.get("from", {})
    if not ENABLED:
        return "Токены сейчас выключены, платить не нужно."
    if msg["chat"]["type"] != "private":
        return f"Пополнить токены можно в личке: https://t.me/{me.get('username', '')}?start=buy"
    tg("sendMessage", chat_id=chat_id, reply_markup=packs_keyboard(user.get("id")),
       text="Выбери пакет. Оплата звёздами Telegram.\n" + balance_text(user.get("id"), user))
    return ""


def command(name, chat_id, msg, argument):
    """Команды токенов. None, если команда не про них."""
    user = msg.get("from", {})
    uid = user.get("id")
    if name in ("/balance", "/tokens"):
        return balance_text(uid, user)
    if name in ("/buy", "/donate"):
        return buy_text(chat_id, msg)
    if name == "/promo":
        if not argument.strip():
            return "Напиши промокод так: /promo КОД"
        return promo_apply(uid, argument.strip().split()[0])
    if name in ("/stop", "/news"):
        return news_command(name, chat_id, msg)
    if name in ("/ref", "/invite"):
        if msg["chat"]["type"] != "private":
            return f"Ссылку для друзей лучше брать в личке: https://t.me/{me.get('username', '')}?start=ref_{uid}"
        return ref_text(uid)
    if name == "/payments":
        rows = history_of(uid)
        if not rows:
            return "Платежей пока нет."
        lines = [f"{'↩️' if p['refunded'] else '✅'} {html.escape(p['title'])} · ⭐ {p['stars']} · {date_of(p['time'])}\n"
                 f"№ <code>{html.escape(p['charge'])}</code>" for p in rows]
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text="Твои платежи (нажми на номер, чтобы скопировать):\n\n" + "\n\n".join(lines))
        return ""
    if name == "/paysupport":
        return (f"Проблема с оплатой или нужен возврат звёзд? Напиши разработчику {DEVELOPER} и приложи "
                "номер платежа. Токены не списываются за запросы, которые не удались.")
    if name in ("/grant", "/refund", "/billing", "/vip", "/stars"):
        if not is_owner(user):
            return "Это только для владельца."
        return owner_command(name, argument)
    return None


def refund_payment(charge):
    """Возвращает звёзды за платёж и забирает купленное. Текст результата."""
    with lock:
        payment = data["payments"].get(charge)
        if not payment or payment.get("refunded"):
            return "Платёж не найден или уже возвращён."
    try:
        tg("refundStarPayment", user_id=int(payment["uid"]), telegram_payment_charge_id=charge)
    except Exception as e:
        return "Telegram не вернул звёзды: " + safe(e)
    with lock:
        payment["refunded"] = True
        rec = account(payment["uid"])
        rec["stars"] = max(0, rec["stars"] - payment["stars"])
        kind = payment.get("kind", "tokens")
        if kind == "tokens":
            rec["paid"] = max(0, rec["paid"] - payment["tokens"])
        elif kind == "vip":
            rec["vip_until"] = max(0, rec.get("vip_until", 0) - VIP_DAYS * 86400)
        elif kind == "key":
            rec["keyplan"] = {"status": "refunded", "charge": charge}
        elif kind == "noads":
            rec["noads"] = False
        elif kind in ("codex", "codexkey"):
            cx = rec.setdefault("codex", {})
            alive = [p for c, p in data["payments"].items() if p["uid"] == payment["uid"] and c != charge
                     and not p.get("refunded") and p.get("kind") in ("codex", "codexkey")]
            cx["plan"] = "key" if any(p["kind"] == "codexkey" for p in alive) else "pro" if alive else ""
            if cx["plan"] != "key":
                cx.pop("byok", None)  # без тарифа ключ другой нейросети не нужен
        save()
    return f"Вернул {payment['stars']} ⭐ человеку {payment['uid']}, забрал купленное."


def owner_command(name, argument):
    parts = argument.split()
    if name == "/stars":
        real = real_balance()
        with lock:
            counted = sum(p["stars"] for p in data["payments"].values() if not p.get("refunded"))
        return ("На балансе бота по данным Telegram: " + (f"{real} ⭐" if real is not None else "не получилось узнать")
                + f"\nПо платежам, которые видел бот: {counted} ⭐ (без возвратов)."
                + "\nВывод: баланс бота в Telegram → «Вывести», от 1000 ⭐ и через 21 день после получения.")
    if name == "/billing":
        with lock:
            users = data["users"]
            stars = sum(p["stars"] for p in data["payments"].values() if not p.get("refunded"))
            vips = sum(1 for u in users.values() if vip_active(u))
            waiting = sum(1 for u in users.values() if (u.get("keyplan") or {}).get("status") == "pending")
            return (f"Людей: {len(users)}, платежей: {len(data['payments'])}, звёзд получено: {stars}\n"
                    f"VIP: {vips}, ждут ключ: {waiting}\n"
                    "Всё это удобнее смотреть и менять в админке приложения.\n"
                    "/grant ID N; /vip ID дни|forever|off; /refund номер_платежа")
    if name == "/grant":
        if len(parts) != 2 or not parts[0].lstrip("-").isdigit() or not parts[1].lstrip("-").isdigit():
            return "Формат: /grant ID_человека число (можно отрицательное, чтобы забрать)."
        return f"Готово. У {parts[0]} теперь купленных токенов: {num(grant(parts[0], int(parts[1])))}."
    if name == "/vip":
        if len(parts) != 2 or not parts[0].isdigit():
            return "Формат: /vip ID дни | forever | off"
        arg = parts[1].lower()
        if arg == "off":
            return f"VIP у {parts[0]}: {set_vip(parts[0], off=True)}."
        if arg in ("forever", "навсегда"):
            return f"VIP у {parts[0]}: {set_vip(parts[0], forever=True)}."
        if arg.isdigit() and 0 < int(arg) <= 3650:
            return f"VIP у {parts[0]}: {set_vip(parts[0], days=int(arg))}."
        return "Формат: /vip ID дни | forever | off"
    if len(parts) != 1:
        return "Формат: /refund номер_платежа (он есть в админке и в уведомлении об оплате)."
    return refund_payment(parts[0])


# ---------- события Telegram ----------
def on_callback(cq):
    """Кнопки выбора пакета. True, если нажатие обработано."""
    code = cq.get("data", "")
    if code == "sub:check":
        ok = check_sub(cq["from"]["id"], fresh=True)
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], show_alert=not ok,
               text="Подписка есть, пользуйся ботом!" if ok else f"Подписки пока нет. Подпишись на {CHANNEL} и нажми ещё раз.")
        except Exception as e:
            log.warning("sub:check: %s", safe(e))
        return True
    if not code.startswith("buy:"):
        return False
    try:
        uid = cq["from"]["id"]
        send_invoice(uid, uid, code[4:])
        tg("answerCallbackQuery", callback_query_id=cq["id"])
    except Exception as e:
        log.warning("Счёт не создан: %s", safe(e))
        text = str(e) if isinstance(e, BotError) else "Не получилось открыть оплату, попробуй позже."
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text[:190], show_alert=True)
        except Exception:
            pass
    return True


def on_pre_checkout(query):
    """Telegram ждёт ответ за 10 секунд: проверяем, что платёж наш, сумма сходится и покупка возможна."""
    error = "Платёж не прошёл проверку."
    try:
        item_id, uid = query.get("invoice_payload", "").split(":")
        item = find_item(item_id)
        ok = bool(item and query.get("currency") == "XTR" and query.get("total_amount") == price_for(uid, item)
                  and str(query["from"]["id"]) == uid)
        if ok:
            check_can_buy(uid, item_id)
    except BotError as e:
        ok, error = False, str(e)
    except Exception:
        ok = False
    try:
        params = {"pre_checkout_query_id": query["id"], "ok": ok}
        if not ok:
            params["error_message"] = error[:200]
        tg("answerPreCheckoutQuery", **params)
    except Exception as e:
        log.warning("pre_checkout: %s", safe(e))


def on_payment(msg):
    """Оплата прошла: начисляем купленное. Повторное уведомление с тем же номером ничего не начисляет."""
    payment = msg["successful_payment"]
    charge = payment.get("telegram_payment_charge_id", "")
    try:
        item_id, uid = payment.get("invoice_payload", "").split(":")
        item = find_item(item_id)
        assert item
    except Exception:
        log.warning("Платёж с непонятным payload: %s", safe(payment.get("invoice_payload", "")))
        return
    stars = payment.get("total_amount", item["stars"])
    payer = msg.get("from", {})
    with lock:
        if not charge or charge in data["payments"]:
            return
        rec = account(uid)
        if payer:
            rec["name"] = (payer.get("first_name") or "") + (f" @{payer['username']}" if payer.get("username") else "")
        used = (rec.pop("discount", None) or {}).get("code", "")  # скидка действует на одну покупку
        data["payments"][charge] = {"uid": uid, "stars": stars, "kind": item["kind"], "tokens": item["tokens"],
                                    "time": int(time.time()), "promo": used}
        rec["stars"] += stars
        if item["kind"] == "tokens":
            rec["paid"] += item["tokens"]
        elif item["kind"] == "vip":
            if not rec.get("vip_forever"):
                rec["vip_until"] = max(rec.get("vip_until", 0), time.time()) + VIP_DAYS * 86400
        elif item["kind"] == "noads":
            rec["noads"] = True
        elif item["kind"] in ("codex", "codexkey"):
            cx = rec.setdefault("codex", {})
            if item["kind"] == "codexkey" or cx.get("plan") != "key":
                cx["plan"] = "key" if item["kind"] == "codexkey" else "pro"
        else:
            rec["keyplan"] = {"status": "pending", "charge": charge, "stars": stars, "at": int(time.time())}
        save()
        who, balance, until = rec["name"] or uid, rec["paid"], rec.get("vip_until", 0)
    if item["kind"] == "tokens":
        text = f"Спасибо! Начислено {item['tokens']} токенов, теперь у тебя купленных: {num(balance)}."
    elif item["kind"] == "vip":
        text = "Спасибо! VIP " + ("навсегда." if rec.get("vip_forever") else f"до {date_of(until)}.") + " Токены без лимита."
    elif item["kind"] == "noads":
        core.update_chat(int(uid), news=False)
        text = "Спасибо! Новости и реклама отключены навсегда."
    elif item["kind"] == "codex":
        text = "Спасибо! CloudCodex PRO открыт: редактор кода с ИИ без лимита. Он во вкладке CloupCode и на сайте /cloupcodex."
    elif item["kind"] == "codexkey":
        text = ("Спасибо! CloudCodex без лимита, и теперь можно подключить ключ другой нейросети: в редакторе "
                "нажми на статус вверху → «Свой ключ».")
    else:
        text = "Спасибо! Ваш платёж на модерации, ожидайте ключ. Как только его подключат, я напишу сюда."
        notify_owners(f"Новая оплата тарифа с ключом: {who} (ID {uid}), {stars} ⭐. "
                      "Открой админку → «Заявки на ключ» и подключи ключ.")
    try:
        tg("sendMessage", chat_id=msg["chat"]["id"], parse_mode="HTML",
           text=f"🧾 {html.escape(text)}\n\nНомер платежа (нажми, чтобы скопировать):\n<code>{html.escape(charge)}</code>")
    except Exception as e:
        log.warning("Благодарность не отправлена: %s", safe(e))


def out_of_tokens_markup():
    username = me.get("username")
    return {"inline_keyboard": [[{"text": "⭐ Пополнить токены", "url": f"https://t.me/{username}?start=buy"}]]} if username else None


# ---------- промокоды ----------
PROMO_TYPES = {"tokens": "токены", "vip": "дни VIP", "noads": "без новостей и рекламы",
               "discount_percent": "скидка в процентах", "discount_stars": "скидка в звёздах"}


def promo_norm(code):
    return re.sub(r"[^A-Z0-9_-]", "", str(code).upper())


def promo_text(promo):
    kind, value = promo["type"], promo["value"]
    return {"tokens": lambda: f"+{num(value)} токенов", "vip": lambda: f"VIP на {int(value)} дн.",
            "noads": lambda: "новости и реклама отключены навсегда",
            "discount_percent": lambda: f"скидка {int(value)}% на следующую покупку",
            "discount_stars": lambda: f"скидка {int(value)} ⭐ на следующую покупку"}[kind]()


def discount_text(rec):
    discount = rec.get("discount") or {}
    if discount.get("percent"):
        return f"Скидка {discount['percent']}% на следующую покупку (код {discount.get('code', '')})"
    if discount.get("stars"):
        return f"Скидка {discount['stars']} ⭐ на следующую покупку (код {discount.get('code', '')})"
    return ""


def promo_create(code, kind, value, max_uses=0, days=0, note=""):
    """Создаёт промокод. Пустой код придумывается сам. Возвращает код."""
    if kind not in PROMO_TYPES:
        raise BotError("Неизвестный тип промокода.")
    try:
        value = float(value) if kind == "tokens" else int(float(value or 0))
        max_uses, days = int(max_uses or 0), int(days or 0)
    except (TypeError, ValueError):
        raise BotError("Числа заданы неверно.")
    limits = {"tokens": (0.5, 1000000), "vip": (1, 3650), "noads": (0, 0), "discount_percent": (1, 99),
              "discount_stars": (1, 100000)}[kind]
    if kind != "noads" and not limits[0] <= value <= limits[1]:
        raise BotError(f"Значение для этого типа: от {num(limits[0])} до {num(limits[1])}.")
    if max_uses < 0 or days < 0 or days > 3650:
        raise BotError("Лимиты заданы неверно.")
    code = promo_norm(code) or "CLOUP-" + secrets.token_hex(3).upper()
    if not 3 <= len(code) <= 24:
        raise BotError("Код: от 3 до 24 символов (латиница, цифры, - и _).")
    with lock:
        if code in data["promos"]:
            raise BotError("Такой код уже есть.")
        data["promos"][code] = {"type": kind, "value": value, "max": max_uses, "used": 0, "users": {},
                                "expires": int(time.time() + days * 86400) if days else 0, "active": True,
                                "created": int(time.time()), "note": str(note)[:80]}
        save()
    return code


def promo_list():
    with lock:
        rows = [{"code": code, "type": p["type"], "kind_name": PROMO_TYPES[p["type"]], "desc": promo_text(p),
                 "max": p["max"], "used": p["used"], "expires": p["expires"], "active": p["active"],
                 "note": p.get("note", ""), "created": p["created"]} for code, p in data["promos"].items()]
    rows.sort(key=lambda r: -r["created"])
    return rows


def promo_toggle(code):
    with lock:
        promo = data["promos"].get(promo_norm(code))
        if not promo:
            raise BotError("Нет такого промокода.")
        promo["active"] = not promo["active"]
        save()
        return promo["active"]


def promo_delete(code):
    with lock:
        if data["promos"].pop(promo_norm(code), None) is None:
            raise BotError("Нет такого промокода.")
        save()


def set_noads(uid):
    with lock:
        account(uid)["noads"] = True
        save()
    core.update_chat(int(uid), news=False)


def promo_apply(uid, code):
    """Человек вводит промокод. Возвращает, что получил."""
    now, key = time.time(), str(uid)
    tries = [t for t in attempts.get(key, []) if now - t < 3600]
    if len(tries) >= 8:
        raise BotError("Слишком много неверных попыток, попробуй через час.")
    code = promo_norm(code)
    with lock:
        promo = data["promos"].get(code)
        error = ""
        if not code or not promo or not promo["active"]:
            error = "Такого промокода нет."
        elif promo["expires"] and promo["expires"] < now:
            error = "Срок промокода закончился."
        elif promo["max"] and promo["used"] >= promo["max"]:
            error = "Промокод уже разобрали."
        elif key in promo["users"]:
            error = "Ты уже использовал этот промокод."
        if error:
            tries.append(now)
            attempts[key] = tries
            raise BotError(error)
        promo["used"] += 1
        promo["users"][key] = int(now)
        rec = account(uid)
        kind, value = promo["type"], promo["value"]
        if kind == "tokens":
            rec["paid"] += value
        elif kind == "vip":
            if not rec.get("vip_forever"):
                rec["vip_until"] = max(rec.get("vip_until", 0), now) + int(value) * 86400
        elif kind == "discount_percent":
            rec["discount"] = {"code": code, "percent": int(value)}
        elif kind == "discount_stars":
            rec["discount"] = {"code": code, "stars": int(value)}
        save()
        message = promo_text(promo)
    if kind == "noads":
        set_noads(uid)
    return f"Промокод принят: {message}."


# ---------- новости и реклама ----------
def news_command(command, chat_id, msg):
    """/news включает новости, /stop отключает: бесплатно только владельцу, остальным это платный пакет навсегда."""
    user = msg.get("from", {})
    uid = user.get("id")
    group = msg["chat"]["type"] != "private"
    if command == "/news":
        core.update_chat(chat_id, news=True)
        return "Новости и реклама включены."
    if not (is_owner(user) or has_noads(uid)):
        price = noads_price()
        tg("sendMessage", chat_id=chat_id, text=f"Новости и реклама приходят всем. Отключить их навсегда можно "
           f"разовой оплатой {price} ⭐.", reply_markup={"inline_keyboard": [[
               {"text": f"⭐ Отключить за {price}", "callback_data": "buy:noads"}]]})
        return ""
    if group:
        try:
            status = tg("getChatMember", chat_id=chat_id, user_id=uid).get("status")
        except Exception:
            status = ""
        if status not in ("creator", "administrator"):
            return "В группе новости отключают только админы."
    core.update_chat(chat_id, news=False)
    return "Новости и реклама отключены. /news включит их обратно."


# ---------- для админки ----------
def real_balance():
    """Сколько звёзд сейчас на балансе бота по данным Telegram. None, если Telegram не ответил."""
    try:
        result = tg("getMyStarBalance")
        return int(result.get("amount", 0))
    except Exception as e:
        log.warning("Баланс звёзд не получен: %s", safe(e))
        return None



def admin_data():
    """Всё, что владелец видит в админке: сводка, люди, заявки на ключ, платежи и что делает бот."""
    import bans
    import monitor
    with lock:
        users = [(uid, dict(rec)) for uid, rec in data["users"].items()]
        payments = sorted(data["payments"].items(), key=lambda kv: -kv[1]["time"])
        names = {uid: rec.get("name", "") for uid, rec in users}
        stars = sum(p["stars"] for p in data["payments"].values() if not p.get("refunded"))
    for _, rec in users:
        if rec["day"] != today():
            rec["used"] = 0
    rows = [{"id": uid, "name": rec.get("name", ""), "paid": rec["paid"], "free": free_left(rec),
             "spent": rec["spent"], "stars": rec["stars"], "plan": plan_text(rec),
             "vip": vip_active(rec), "key": (rec.get("keyplan") or {}).get("status", ""), "last": rec.get("last", 0),
             "refs": rec.get("ref_count", 0), "banned": bool(bans.status(uid))}
            for uid, rec in users]
    rows.sort(key=lambda r: -r["last"])
    pending = [{"id": r["id"], "name": r["name"], "stars": dict(users)[r["id"]]["keyplan"].get("stars", 0),
                "at": dict(users)[r["id"]]["keyplan"].get("at", 0)} for r in rows if r["key"] == "pending"]
    feed = [{"at": e["at"], "kind": e["kind"], "chat": e["chat"], "who": e["who"], "ask": e["ask"], "text": e["text"]}
            for e in monitor.snapshot()["events"][:40]]
    return {"enabled": ENABLED, "stars_real": real_balance(),
            "sub_error": sub_state["error"] if REQUIRE_SUB else "", "channel": CHANNEL,
            "stats": {"users": len(rows), "payments": len(payments), "stars": stars,
                                          "vip": sum(1 for r in rows if r["vip"]), "pending": len(pending)},
            "users": rows[:150], "pending": pending,
            "payments": [{"charge": c, "uid": p["uid"], "name": names.get(p["uid"], ""), "stars": p["stars"],
                          "kind": p.get("kind", "tokens"), "title": pay_title(p), "time": p["time"],
                          "refunded": bool(p.get("refunded"))} for c, p in payments[:60]],
            "events": feed}


core.usage_hook = on_usage
load()
