"""Ферма, коины, каталог и мелкие команды Cloup, которых не было в iris.py. Данные лежат в iris.json (в данных чата).

«Ферма» как в Cloup: раз в 4 часа даёт бесплатные коины Cloup (c¢), сумма зависит от урожайности и звёздности (репутации).
Сайт читает общий срез через farm.snapshot() (адрес /farm.json); в срез попадают только чаты, которые сами написали «каталог добавить».
"""
import random
import time

import iris
from iris import cmd, esc

COOLDOWN = 4 * 3600
YIELDS = [(0.5, "засуха"), (0.8, "скромный урожай"), (1.0, "обычный урожай"), (1.4, "хороший урожай"), (2.0, "рекордный урожай")]
WEIGHTS = [10, 25, 40, 20, 5]


def wallet(c, uid=None):
    return c.c.setdefault("farm", {}).setdefault(str(uid or c.uid), {"coins": 0, "last": 0, "farmed": 0})


def span(seconds):
    m = (int(seconds) + 59) // 60
    return f"{m // 60} ч {m % 60} мин" if m >= 60 else f"{m} мин"


def stars(c, uid):
    return max(0, c.c["rep"].get(str(uid), 0)) // 10


def who(c, uid):
    return esc(iris.display(c.cid, int(uid)))


# =====================  ФЕРМА И КОИНЫ  =====================

@cmd("ферма", "фарма", "фармить", "бизнес", "работа", "работать", key="ферма", bare=True)
def farm_cmd(c):
    p, now = wallet(c), time.time()
    wait = int(p["last"] + COOLDOWN - now)
    if wait > 0:
        return c.say(f"🌾 Урожай ещё не созрел. Следующая ферма через {span(wait)}. Баланс: {p['coins']} c¢.")
    mult, label = random.choices(YIELDS, WEIGHTS)[0]
    star = stars(c, c.uid)
    gain = max(1, int(random.randint(15, 30) * mult * (1 + min(star, 20) * 0.1)))
    p["coins"] += gain
    p["last"], p["farmed"] = now, p["farmed"] + 1
    c.say(f"🌾 {esc(label.capitalize())}! Звёздность {star} ✨\nПолучено <b>{gain} c¢</b>. Баланс: {p['coins']} c¢. Следующая ферма через 4 ч.")


@cmd("баланс", "мешок", "мой мешок", "коины", "мои коины", key="мешок", bare=True)
def balance(c):
    p = wallet(c)
    left = int(p["last"] + COOLDOWN - time.time())
    c.say(f"👝 Мешок: <b>{p['coins']} c¢</b> · ферм сделано: {p['farmed']}\n"
          + ("🌾 Ферма готова: напиши «ферма»." if left <= 0 else f"🌾 Ферма через {span(left)}."))


@cmd("передать", "перевод", key="передать")
def give(c):
    uid, name = c.target()
    if uid is None:
        return
    found = next((int(w) for w in c.arg.split() if w.isdigit()), 0)
    if found < 1:
        return c.say("Сумма: «!передать 50 @ник».")
    p = wallet(c)
    if uid == c.uid:
        return c.say("Себе передавать незачем.")
    if p["coins"] < found:
        return c.say(f"Не хватает: в мешке {p['coins']} c¢.")
    p["coins"] -= found
    wallet(c, uid)["coins"] += found
    c.say(f"👝 Передано {found} c¢ участнику {esc(name)}.")


@cmd("бкоин", key="бкоин")
def to_chat(c):
    amount = next((int(w) for w in c.arg.split() if w.isdigit()), 0)
    p = wallet(c)
    if amount < 1 or amount > p["coins"]:
        return c.say(f"Сколько коинов отправить чату? В мешке {p['coins']} c¢: «!бкоин 50».")
    p["coins"] -= amount
    c.c["bank"] = c.c.get("bank", 0) + amount
    donors = c.c.setdefault("donors", {})
    donors[str(c.uid)] = donors.get(str(c.uid), 0) + amount
    c.say(f"🏦 В копилку чата зачислено {amount} c¢. Теперь там {c.c['bank']} c¢.")


@cmd("штоп", key="бкоин")
def donors(c):
    rows = sorted(c.c.get("donors", {}).items(), key=lambda kv: -kv[1])[:15]
    c.say("🏦 <b>Вложившие в чат</b>\n" + "\n".join(f"{i}. {who(c, u)}: {v} c¢" for i, (u, v) in enumerate(rows, 1))
          if rows else "Никто не вкладывал: «!бкоин 50».")


@cmd("бтоп", "бтоп дня", key="бтоп")
def chat_top(c):
    rows = sorted(((ch.get("title") or "Чат", ch.get("bank", 0)) for ch in iris.data["chats"].values() if ch.get("bank")),
                  key=lambda r: -r[1])[:10]
    c.say("🏦 <b>Топ чатов по копилке</b>\n" + "\n".join(f"{i}. {esc(t)}: {v} c¢" for i, (t, v) in enumerate(rows, 1))
          if rows else "Копилки пусты.")


@cmd("топ фермеров", "богачи", "топ мешков", key="топ фермеров")
def top(c):
    rows = sorted(c.c.get("farm", {}).items(), key=lambda kv: -kv[1]["coins"])[:10]
    c.say("🏆 <b>Топ мешков</b>\n" + "\n".join(f"{i}. {who(c, u)}: {p['coins']} c¢ · ферм {p['farmed']}" for i, (u, p) in enumerate(rows, 1))
          if rows else "Фермеров пока нет: «!ферма».")


# =====================  КАТАЛОГ  =====================

@cmd("каталог добавить", "+каталог", key="управление каталогом", rank=3)
def catalog_add(c):
    c.c["catalog"] = True
    c.c["desc"] = c.arg.strip()[:300]
    c.say("📚 Чат добавлен на сайт-каталог (название, число участников, актив, копилка). «!каталог удалить» уберёт его. "
          "Ссылка для вступления берётся из «!+чат ссылка».")


@cmd("каталог удалить", "-каталог", key="управление каталогом", rank=3)
def catalog_del(c):
    c.c["catalog"] = False
    c.say("📚 Чат убран из каталога.")


# =====================  МЕЛКИЕ КОМАНДЫ CLOUP  =====================

@cmd("+гражданство", key="гражданство")
def citizen_add(c):
    lst = c.c.setdefault("citizens", [])
    if c.uid not in lst:
        lst.append(c.uid)
    c.say("🏡 Теперь ты гражданин этого чата.")


@cmd("все граждане", "кто граждане", "кто гражданин", key="гражданство")
def citizens(c):
    lst = c.c.get("citizens", [])
    c.say("🏡 <b>Граждане чата</b>\n" + "\n".join(who(c, u) for u in lst[:50]) if lst else "Граждан пока нет: «!+гражданство».")


@cmd("ники", key="ники")
def nicks(c):
    rows = [(uid, r["nick"]) for uid, r in c.c["users"].items() if r.get("nick")][:50]
    c.say("🏷 <b>Ники чата</b>\n" + "\n".join(f"{who(c, u)} — {esc(n)}" for u, n in rows) if rows else "Ников нет: «!+ник имя».")


@cmd("снять вышедших", key="снять вышедших", rank=3)
def drop_left(c):
    gone = [u for u in list(c.c["ranks"]) if c.c["users"].get(u, {}).get("left")]
    for u in gone:
        c.c["ranks"].pop(u, None)
    c.say(f"Снято вышедших модераторов: {len(gone)}.")


@cmd("+подписка", key="подписки")
def sub_add(c):
    uid, name = c.target()
    if uid is None or uid == c.uid:
        return
    mine = c.c.setdefault("subs", {}).setdefault(str(c.uid), [])
    if uid in mine:
        return c.say("Ты уже подписан.")
    if len(mine) >= 50:
        return c.say("Максимум 50 подписок.")
    mine.append(uid)
    c.say(f"➕ Подписка на {esc(name)} оформлена.")


@cmd("-подписка", key="подписки")
def sub_del(c):
    uid, name = c.target()
    mine = c.c.setdefault("subs", {}).setdefault(str(c.uid), [])
    if uid in mine:
        mine.remove(uid)
        c.say(f"➖ Подписка на {esc(name)} снята.")
    elif uid is not None:
        c.say("Ты не был подписан.")


@cmd("мои подписки", key="подписки")
def my_subs(c):
    mine = c.c.get("subs", {}).get(str(c.uid), [])
    c.say("📌 <b>Твои подписки</b>\n" + "\n".join(who(c, u) for u in mine) if mine else "Подписок нет.")


@cmd("мои сабы", "подписчики", key="подписки")
def my_fans(c):
    fans = [u for u, lst in c.c.get("subs", {}).items() if c.uid in lst]
    c.say("👥 <b>Твои подписчики</b>\n" + "\n".join(who(c, u) for u in fans[:50]) if fans else "Подписчиков нет.")


@cmd("созвать своих", "позвать своих", key="созвать своих")
def call_fans(c):
    fans = [u for u, lst in c.c.get("subs", {}).items() if c.uid in lst][:20]
    c.say(" ".join(iris.tag(c.cid, int(u)) for u in fans) + "\n👋 Тебя зовёт " + who(c, c.uid) if fans else "Подписчиков нет.")


@cmd("топ браков", key="топ браков")
def marriage_top(c):
    live = sorted((m for m in c.c["marriages"] if not m.get("ended")), key=lambda m: m["since"])[:10]
    now = time.time()
    c.say("💍 <b>Самые долгие браки</b>\n" + "\n".join(
        f"{i}. {who(c, m['a'])} + {who(c, m['b'])}: {int((now - m['since']) // 86400)} дн."
        for i, m in enumerate(live, 1)) if live else "Браков пока нет.")


iris.REG.sort(key=lambda item: -len(item[0]))


# =====================  СРЕЗ ДЛЯ САЙТА  =====================

def snapshot():
    chats, farmers = [], []
    day = iris.day_key(time.time())
    with iris.lock:
        for chat in iris.data["chats"].values():
            if not chat.get("catalog") or not chat.get("title"):
                continue
            users = chat.get("users", {})
            chats.append({"title": chat["title"], "desc": chat.get("desc", ""), "members": sum(1 for u in users.values() if not u.get("left")),
                          "since": chat.get("since", 0), "active": sum(u.get("n", 0) for u in users.values()),
                          "today": sum(u.get("d", {}).get(day, 0) for u in users.values()), "coins": chat.get("bank", 0),
                          "link": chat.get("link") or ""})
            for uid, p in (chat.get("farm") or {}).items():
                farmers.append({"name": (users.get(uid) or {}).get("name") or "Фермер", "chat": chat["title"],
                                "coins": p["coins"], "farmed": p["farmed"]})
    farmers.sort(key=lambda x: -x["coins"])
    return {"chats": chats, "farmers": farmers[:30], "have": sorted({p.lower() for p, *_ in iris.REG})}
