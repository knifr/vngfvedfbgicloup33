"""API мини-приложения. Пользователь проверяется по подписи Telegram."""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
from urllib.parse import parse_qsl, urlparse

import requests

import admin_post
import bans
import billing
import chatlinks
import codex
import websession
import clone
import event
import features
import media
import monitor
import pages
import stickers
from core import (PUBLIC_URL, ALLOWED_USERS, BOT_TOKEN, DEVELOPER, STYLES, VERSION, BotError, bot_name, me,
                  chat_info, chat_locks, chat_style, history, is_owner, log, safe, save_style, send, set_talk, state,
                  state_lock, transcribe, update_chat)

last_request = {}
# поиск Google для куба: ключи хранятся только в переменных Render, в страницу они не попадают
GOOGLE_KEY = os.environ.get("GOOGLE_API_KEY", "").strip()
GOOGLE_CX = os.environ.get("GOOGLE_CX", "").strip()


def google_search(query, start=1):
    """Пять результатов Google Custom Search. Ключ не попадает ни в ответ, ни в логи."""
    if not (GOOGLE_KEY and GOOGLE_CX):
        raise BotError("Поиск Google не подключён.")
    try:
        r = requests.get("https://www.googleapis.com/customsearch/v1", timeout=15, params={
            "key": GOOGLE_KEY, "cx": GOOGLE_CX, "q": query[:300], "num": 5, "lr": "lang_ru",
            "start": max(1, min(91, start))})
    except requests.RequestException:
        raise BotError("Google не ответил, попробуй чуть позже.")
    if r.status_code == 429:
        raise BotError("Лимит запросов Google на сегодня исчерпан.")
    if not r.ok:
        log.warning("Google Search: HTTP %s", r.status_code)
        raise BotError("Поиск Google сейчас недоступен.")
    items = []
    for item in r.json().get("items", []):
        link = str(item.get("link", ""))
        if not link.startswith(("http://", "https://")):
            continue
        meta = ((item.get("pagemap") or {}).get("metatags") or [{}])[0]
        items.append({"title": str(item.get("title", "Без названия"))[:200], "url": link[:500],
                      "domain": (urlparse(link).hostname or "").removeprefix("www."),
                      "snippet": str(item.get("snippet", ""))[:300],
                      "date": str(meta.get("article:published_time") or meta.get("og:updated_time") or "")[:10]})
    return {"items": items, "next": start + 5}


def check_init_data(init_data):
    """Возвращает данные пользователя, если подпись верна и не старше суток."""
    try:
        fields = dict(parse_qsl(init_data, strict_parsing=True))
        received = fields.pop("hash")
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if time.time() - int(fields["auth_date"]) > 86400:
            return None
        user = json.loads(fields["user"])
        return user if isinstance(user.get("id"), int) else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def throttle(user_id):
    if time.time() - last_request.get(user_id, 0) < 2:
        raise BotError("Не так быстро.")
    last_request[user_id] = time.time()


def read_upload(body):
    try:
        data = base64.b64decode(str(body.get("data", "")), validate=True)
    except ValueError:
        data = b""
    if not data:
        raise BotError("Файл пустой или не прочитался.")
    if len(data) > 5 * 1024 * 1024:
        raise BotError("В приложении файлы до 5 МБ. Побольше пришли боту в чат.")
    return data


def api(action, body, ask, ask_file, look=None, code=None):
    """Возвращает (HTTP-код, ответ). ask, ask_file и look отвечают на сообщения, файлы и кадры камеры."""
    if action == "web_config":  # сайт: как зовут бота, чтобы показать кнопку входа
        return 200, {"bot": me.get("username", "")}
    if action == "web_login":
        user = websession.check_widget(body.get("auth") or {})
        if not user:
            return 401, {"error": "Вход не подтверждён. Попробуй ещё раз."}
        return 200, {"session": websession.make_session(user), "uid": user["id"]}
    user = check_init_data(str(body.get("initData", ""))) or websession.check_session(body.get("session", ""))
    if not user:
        return 401, {"error": "Открой приложение из Telegram или войди на сайте заново."}
    uid, owner = user["id"], is_owner(user)
    if not owner:  # забанен: приложение покажет экран бана со ссылкой на причину
        banned = bans.status(uid)
        if banned:
            return 403, {"error": bans.ban_text(banned), "banned": banned}
    if ALLOWED_USERS and str(uid) not in ALLOWED_USERS and not owner:
        return 403, {"error": "Доступ закрыт."}
    if action.startswith("admin_") and not owner:
        return 403, {"error": "Только для владельца."}
    text = str(body.get("text", "")).strip()[:12000 if action.startswith("code_") else 3500]
    billing.begin(uid, user)  # платные действия спишут токены этого человека
    try:
        if action == "chat_link":
            token = chatlinks.create(uid, body.get("title", ""), body.get("items"), str(body.get("old", "")) or None)
            return 200, {"token": token, "url": f"{PUBLIC_URL}/c/{token}" if PUBLIC_URL else ""}
        if action == "chat_unlink":
            chatlinks.delete(uid, str(body.get("token", "")))
            return 200, {"ok": True}
        if action == "chat_attach":
            snap = chatlinks.pin(f"code:{uid}" if body.get("code") else uid, str(body.get("token", "")))
            return 200, {"title": snap["title"], "count": len(snap["items"])}
        if action == "chat_import":
            snap = chatlinks.pin(uid, str(body.get("token", "")))
            history[uid].clear()
            return 200, {"title": snap["title"], "items": snap["items"]}
        if action == "promo_apply":
            return 200, {"message": billing.promo_apply(uid, str(body.get("code", "")))}
        if action == "admin_promos":
            return 200, {"promos": billing.promo_list(), "types": billing.PROMO_TYPES}
        if action == "admin_promo_create":
            code = billing.promo_create(body.get("code", ""), str(body.get("type", "")), body.get("value", 0),
                                        body.get("max", 0), body.get("days", 0), body.get("note", ""))
            return 200, {"message": f"Создан промокод {code}", "code": code}
        if action == "admin_promo_toggle":
            return 200, {"message": "Включён" if billing.promo_toggle(str(body.get("code", ""))) else "Выключен"}
        if action == "admin_promo_delete":
            billing.promo_delete(str(body.get("code", "")))
            return 200, {"message": "Удалён"}
        if action == "web_session":  # из приложения в Telegram: сессия для встроенного редактора CloudCodex
            return 200, {"session": websession.make_session(user)}
        if action == "codex_info":
            return 200, codex.info(uid, user)
        if action == "codex_chat":
            throttle(uid)
            return 200, codex.chat_request(uid, user, body)
        if action == "codex_hide_demo":
            codex.hide_demo(uid)
            return 200, {"codex": codex.info(uid, user)}
        if action == "codex_buy":
            item_id = {"pro": "codex", "key": "codexkey"}.get(str(body.get("plan", "")))
            if not item_id or not billing.can_buy(uid, user):
                raise BotError("Это сейчас купить нельзя.")
            return 200, {"url": billing.invoice_link(uid, item_id)}
        if action == "codex_key_set":
            codex.key_set(uid, user, str(body.get("provider", "")), str(body.get("model", "")), str(body.get("key", "")))
            return 200, {"message": "Ключ сохранён: теперь кот отвечает через вашу нейросеть.", "codex": codex.info(uid, user)}
        if action == "codex_key_clear":
            codex.key_clear(uid)
            return 200, {"message": "Ключ удалён.", "codex": codex.info(uid, user)}
        if action == "sub_check":
            return 200, {"ok": billing.check_sub(uid, fresh=True)}
        if action == "billing_info":
            return 200, billing.summary(uid, user)
        if action == "billing_buy":
            if not billing.can_buy(uid, user):
                raise BotError("Тебе токены не нужны.")
            pack = str(body.get("pack", "t0"))
            return 200, {"url": billing.invoice_link(uid, f"t{pack}" if pack.isdigit() else pack)}
        if action == "admin_refund":
            result = billing.refund_payment(str(body.get("charge", "")).strip())
            if result.startswith(("Telegram не вернул", "Платёж не найден")):
                raise BotError(result)
            return 200, {"message": result}
        if action == "admin_bans":
            return 200, bans.admin_data()
        if action == "admin_ban":
            target = str(body.get("id", "")).strip()
            if not target.isdigit():
                raise BotError("Нужен числовой ID человека.")
            if is_owner({"id": int(target)}):
                raise BotError("Владельца забанить нельзя.")
            info = (bans.ban(target, forever=True, reason=str(body.get("reason", ""))) if body.get("forever")
                    else bans.ban(target, days=int(body.get("days", 0)), reason=str(body.get("reason", ""))))
            return 200, {"message": f"Забанил на {info['left_text']}"}
        if action == "admin_unban":
            bans.unban(str(body.get("id", "")).strip())
            return 200, {"message": "Разбанил"}
        if action == "admin_flag_dismiss":
            bans.dismiss_flag(str(body.get("id", "")), int(body.get("at", 0)))
            return 200, {"message": "Флаг убран"}
        if action == "admin_billing":
            return 200, billing.admin_data()
        if action in ("admin_vip", "admin_grant", "admin_key", "admin_key_reject", "admin_key_remove"):
            target = str(body.get("id", "")).strip()
            if not target.isdigit():
                raise BotError("Нужен числовой ID человека.")
            if action == "admin_vip":
                mode = str(body.get("mode", ""))
                if mode == "off":
                    return 200, {"message": "VIP: " + billing.set_vip(target, off=True)}
                if mode == "forever":
                    return 200, {"message": "VIP: " + billing.set_vip(target, forever=True)}
                days = int(body.get("days", 0))
                if not 0 < days <= 3650:
                    raise BotError("Дней должно быть от 1 до 3650.")
                return 200, {"message": "VIP: " + billing.set_vip(target, days=days)}
            if action == "admin_grant":
                tokens = int(body.get("tokens", 0))
                if not tokens or abs(tokens) > 1000000:
                    raise BotError("Укажи число токенов, можно отрицательное.")
                return 200, {"message": f"Токенов купленных теперь: {billing.num(billing.grant(target, tokens))}"}
            if action == "admin_key":
                billing.connect_key(target, str(body.get("key", "")))
                return 200, {"message": "Ключ подключён, человеку написал."}
            if action == "admin_key_remove":
                billing.remove_key(target)
                return 200, {"message": "Ключ отключён."}
            billing.reject_key(target)
            return 200, {"message": "Заявка отклонена, звёзды возвращены."}
        if action == "me":
            saved = state["chats"].get(str(uid), {})
            return 200, {"name": bot_name(uid), "owner": owner, "style": chat_style(uid),
                         "news": saved.get("news", True), "talk": saved.get("talk", False),
                         "developer": DEVELOPER, "version": VERSION, "lang": pages.chat_language(uid),
                         "google": bool(GOOGLE_KEY and GOOGLE_CX), "event": bool(event.current),
                         "reminders": features.list_reminders(uid, uid),
                         "tokens": billing.summary(uid, user)}
        if action == "chat":
            if not text:
                raise BotError("Напиши что-нибудь.")
            throttle(uid)
            text, notice, linked = chatlinks.intercept(uid, text)  # ссылка на прошлый чат
            if linked and not text:
                return 200, {"reply": notice, "linked": linked}
            with chat_locks[uid]:
                result = ask(uid, user, text)
            if linked:
                result["linked"] = linked
            return 200, result
        if action == "code_chat" and code:
            if not text:
                raise BotError("Опиши задачу или вставь код.")
            throttle(uid)
            text, notice, linked = chatlinks.intercept(f"code:{uid}", text)
            if linked and not text:
                return 200, {"reply": notice, "linked": linked}
            with chat_locks[f"code:{uid}"]:
                result = code(uid, user, text)
            if linked:
                result["linked"] = linked
            return 200, result
        if action == "code_file" and code:
            data = read_upload(body)
            throttle(uid)
            with chat_locks[f"code:{uid}"]:
                return 200, code(uid, user, text, str(body.get("name", "file"))[:150], data)
        if action == "code_reset":
            history[f"code:{uid}"].clear()
            chatlinks.unpin(f"code:{uid}")
            return 200, {"ok": True}
        if action == "gsearch":
            if not text:
                raise BotError("Напиши, что искать.")
            throttle(uid)
            return 200, google_search(text, int(body.get("start", 1)))
        if action == "file":
            data = read_upload(body)
            throttle(uid)
            with chat_locks[uid]:
                return 200, ask_file(uid, str(body.get("name", "file"))[:150],
                                     str(body.get("mime", "")), data, text)
        if action == "look" and look:
            data = read_upload(body)
            throttle(uid)
            return 200, look(uid, data, text[:300], str(body.get("prev", ""))[:600], bool(body.get("live")))
        if action == "voice":
            data = read_upload(body)
            throttle(uid)
            return 200, {"text": transcribe(media.to_ogg(data))}
        if action == "reset":
            history[uid].clear()
            chatlinks.unpin(uid)
            return 200, {"ok": True}
        if action == "restore":
            # сервер на бесплатном Render засыпает и забывает диалог: приложение возвращает последние реплики,
            # чтобы бот помнил, о чём шла речь. Только если память диалога пуста, чужие данные не затираем.
            items = body.get("items")
            key = f"code:{uid}" if body.get("code") else uid
            if isinstance(items, list) and not history[key]:
                for item in items[-12:]:
                    if isinstance(item, dict) and str(item.get("text", "")).strip():
                        role = "assistant" if item.get("role") == "bot" else "user"
                        history[key].append({"role": role, "content": str(item["text"])[:6000 if body.get("code") else 3500]})
            return 200, {"ok": True}
        if action == "settings":
            if body.get("news") is False and not owner and not billing.has_noads(uid):
                raise BotError(f"Отключить новости и рекламу можно навсегда за ⭐ {billing.noads_price()}: вкладка «Токены».")
            changes = {k: body[k] for k in ("news",) if isinstance(body.get(k), bool)}
            if isinstance(body.get("talk"), bool):
                set_talk(uid, body["talk"])
            if body.get("style") in STYLES:
                save_style(uid, body["style"])
                history[uid].clear()
            chat_info(uid)
            if body.get("lang") == "auto":
                changes["lang"] = None
            elif body.get("lang") in pages.LANGUAGES:
                changes["lang"] = body["lang"]
            update_chat(uid, **changes)
            return 200, {"ok": True}
        if action == "remind":
            message = features.add_reminder(uid, user, text)
            return 200, {"message": message, "reminders": features.list_reminders(uid, uid)}
        if action == "delremind":
            features.delete_reminder(uid, uid, int(body.get("id", 0)))
            return 200, {"reminders": features.list_reminders(uid, uid)}
        if action == "admin_stats":
            with state_lock:
                saved = [(i, dict(c)) for i, c in state["chats"].items()]
                reminders = len(state["reminders"])
            # режим может читаться из Telegram, поэтому уже без общей блокировки
            chats = [{"id": i, "title": c["title"] or i, "group": int(i) < 0, "news": c["news"],
                      "talk": c["talk"], "style": chat_style(int(i)), "name": bot_name(int(i))}
                     for i, c in saved]
            return 200, {"chats": chats, "reminders": reminders, "stickers": stickers.available()}
        if action == "admin_set":
            chat_id = int(body.get("id", 0))
            if str(chat_id) not in state["chats"]:
                raise BotError("Нет такого чата.")
            changes = {}
            if body.get("style") in STYLES:
                save_style(chat_id, body["style"])
                history[chat_id].clear()
            if isinstance(body.get("talk"), bool):
                set_talk(chat_id, body["talk"])
            update_chat(chat_id, **changes)
            return 200, {"ok": True}
        if action == "admin_post":
            post = admin_post.parse(body)
            if body.get("data"):
                post["photo"] = read_upload(body)
            if not (post["text"] or post["photo"] or post["sticker"] or post["poll"]):
                raise BotError("Нечего отправлять: добавь текст, фото, стикер или опрос.")
            target = str(body.get("target", "me"))
            if target == "me":
                admin_post.send_post(uid, post)
                return 200, {"message": "Отправил тебе в чат с ботом."}
            if target in admin_post.AUDIENCES:
                if len(admin_post.audience(target)) == 0:
                    raise BotError("Некому отправлять: нет подходящих чатов.")

                def run_post():
                    result = admin_post.broadcast(post, target)
                    message = ("Другая рассылка ещё идёт, пост не отправлен." if result is None
                               else f"Пост разослан. Доставлено: {result[0]}, ошибок: {result[1]}.")
                    try:
                        send(uid, message)
                    except Exception as e:
                        log.warning("Отчёт о посте: %s", safe(e))

                threading.Thread(target=run_post, daemon=True).start()
                return 200, {"message": "Отправка запущена, отчёт придёт в личку."}
            if target.lstrip("-").isdigit() and target in state["chats"]:
                count = admin_post.send_post(int(target), post)
                return 200, {"message": f"Отправил в чат, сообщений: {count}."}
            raise BotError("Нет такого чата.")
        if action == "admin_panel":
            return 200, {"url": monitor.link()}
        if action == "admin_broadcast":
            if not text:
                raise BotError("Пустая новость.")

            def run():
                result = features.broadcast(text)
                message = ("Другая рассылка ещё идёт, эта не отправлена." if result is None
                           else f"Рассылка завершена. Доставлено: {result[0]}, ошибок: {result[1]}.")
                try:
                    send(uid, message)
                except Exception as e:
                    log.warning("Отчёт о рассылке: %s", safe(e))

            threading.Thread(target=run, daemon=True).start()
            return 200, {"message": "Рассылка запущена, отчёт придёт в личку."}
        if action == "clone_status":
            return 200, {"clone": clone.status(uid)}
        if action == "clone_set":  # включает и выключает изучение только сам пользователь
            clone.set_enabled(uid, bool(body.get("enabled")))
            return 200, {"clone": clone.status(uid)}
        if action == "clone_talk":
            clone.set_talk(uid, bool(body.get("talk")))
            return 200, {"clone": clone.status(uid)}
        if action == "clone_forget":
            clone.forget(uid)
            return 200, {"clone": clone.status(uid), "message": "Клон забыл всё, данные удалены."}
        if action == "event":  # что показывать пользователю на вкладке «Ивент»
            return 200, {"event": event.public()}
        if action == "event_game":
            code = event.game_code()
            if code is None:
                raise BotError("В этом ивенте нет игры.")
            return 200, {"code": code}
        if action == "event_polls":  # опросы и тест приходят в личку бота
            throttle(uid)
            try:
                count = event.send_polls(uid)
            except BotError:
                raise
            except Exception as e:
                log.warning("Ивент: опросы из приложения: %s", safe(e))
                raise BotError("Не смог прислать вопросы. Напиши мне в чат /start и повтори.")
            return 200, {"message": f"Прислал в чат: {count}. Закрой приложение и отвечай там."}
        if action == "admin_event_get":
            return 200, {"event": event.meta()}
        if action == "admin_event_save":
            return 200, {"event": event.set_event(body.get("event"))}
        if action == "admin_event_clear":
            event.clear()
            return 200, {"event": None, "message": "Ивент выключен."}
        if action == "admin_event_send":
            if not event.current:
                raise BotError("Сначала сохрани ивент.")
            if body.get("target") != "all":  # проверка на себе
                event.send_to(uid)
                return 200, {"message": "Отправил тебе в чат с ботом."}

            def run_event():
                result = event.broadcast()
                message = ("Другая рассылка ещё идёт, ивент не разослан." if result is None
                           else f"Ивент разослан. Доставлено: {result[0]}, ошибок: {result[1]}.")
                try:
                    send(uid, message)
                except Exception as e:
                    log.warning("Отчёт о рассылке ивента: %s", safe(e))

            threading.Thread(target=run_event, daemon=True).start()
            return 200, {"message": "Рассылка ивента запущена, отчёт придёт в личку."}
        return 404, {"error": "Неизвестный запрос."}
    except codex.CodexLocked as e:
        return 423, {"error": str(e), "locked": True, "codex": codex.info(uid, user)}
    except billing.NotSubscribed as e:
        return 403, {"error": str(e), "subscribe": billing.CHANNEL_URL}
    except billing.OutOfTokens as e:
        return 402, {"error": str(e), "tokens": billing.summary(uid, user)}
    except BotError as e:
        billing.refund()
        return 400, {"error": str(e)}
    except (ValueError, TypeError):
        billing.refund()
        return 400, {"error": "Неверный запрос."}
    except Exception as e:
        billing.refund()
        log.error("Приложение: %s", safe(e))
        return 500, {"error": "Что-то пошло не так."}
    finally:
        billing.end()
