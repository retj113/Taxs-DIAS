"""
Такси ДИАС — бот для MAX (версия 3.1).

Что добавлено в этой версии:
- номер телефона клиента: бот сначала просит маршрут, потом номер телефона,
  и только после этого публикует заказ водителям;
- отмена заказа:
  * клиент пишет «отмена» (или /cancel) — его активные заказы снимаются;
  * у водителей есть кнопка «Отменить заказ» на карточке заказа;
- при отмене карточка заказа в чате водителей обновляется,
  клиент получает уведомление;
- всё остальное (статусы, orders.json, обновление через answer) как в v3.
"""

import os
import re
import asyncio
import logging
import json
import time

from dotenv import load_dotenv
from maxapi import Bot, Dispatcher, F
from maxapi.types import (
    MessageCreated,
    MessageCallback,
    BotStarted,
    Command,
    CallbackButton,
    ButtonsPayload,
    Attachment,
)
from maxapi.enums.intent import Intent

load_dotenv()

# ---------- Настройки ----------
BOT_TOKEN = os.getenv("MAX_BOT_TOKEN")
DRIVERS_CHAT_ID = os.getenv("DRIVERS_CHAT_ID")

if not BOT_TOKEN:
    print("❌ Нет MAX_BOT_TOKEN в .env")
    exit(1)
if not DRIVERS_CHAT_ID:
    print("❌ Нет DRIVERS_CHAT_ID в .env")
    exit(1)
DRIVERS_CHAT_ID = int(DRIVERS_CHAT_ID)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("taxi")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ---------- Хранилище заказов (с сохранением в файл) ----------
DATA_FILE = "orders.json"

ACTIVE_STATUSES = ("waiting", "accepted", "arrived")

CANCEL_WORDS = ("отмена", "отменить", "отмените", "cancel", "/cancel")


def load_orders():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return {int(k): v for k, v in json.load(f).items()}
        except Exception as e:
            log.error(f"Ошибка чтения orders.json: {e}")
    return {}


def save_orders(data):
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {str(k): v for k, v in data.items()},
                f,
                ensure_ascii=False,
                indent=2,
            )
    except Exception as e:
        log.error(f"Ошибка записи orders.json: {e}")


orders = load_orders()
order_counter = max([int(k) for k in orders.keys()], default=0)

if orders:
    log.info(f"Загружено {len(orders)} заказов из orders.json")

# Черновики: клиент прислал маршрут, ждём номер телефона
# {client_chat_id: {"text": ..., "ts": ...}}
drafts: dict = {}

DRAFT_TTL = 600  # черновик живёт 10 минут


# ---------- Клавиатуры ----------
def kb_accept(order_id: int) -> Attachment:
    return Attachment(
        type="inline_keyboard",
        payload=ButtonsPayload(
            buttons=[[
                CallbackButton(
                    text="✅ Принять заказ",
                    payload=f"accept:{order_id}",
                    intent=Intent.POSITIVE,
                ),
                CallbackButton(
                    text="❌ Отменить заказ",
                    payload=f"cancel:{order_id}",
                    intent=Intent.NEGATIVE,
                ),
            ]]
        ),
    )


def kb_arrived(order_id: int) -> Attachment:
    return Attachment(
        type="inline_keyboard",
        payload=ButtonsPayload(
            buttons=[[CallbackButton(
                text="📍 Я на месте",
                payload=f"arrived:{order_id}",
                intent=Intent.POSITIVE,
            )]]
        ),
    )


def kb_done(order_id: int) -> Attachment:
    return Attachment(
        type="inline_keyboard",
        payload=ButtonsPayload(
            buttons=[[CallbackButton(
                text="🏁 Заказ выполнен",
                payload=f"done:{order_id}",
                intent=Intent.POSITIVE,
            )]]
        ),
    )


# ---------- Помощники ----------
def driver_name_of(callback_user) -> str:
    name = getattr(callback_user, "name", None)
    if name:
        return name
    first = getattr(callback_user, "first_name", "") or ""
    last = getattr(callback_user, "last_name", "") or ""
    return (first + " " + last).strip() or "водитель"


def user_id_of(callback_user):
    for attr in ("user_id", "id"):
        val = getattr(callback_user, attr, None)
        if val is not None:
            return val
    return None


def looks_like_route(text: str) -> bool:
    t = text.strip().lower()
    if len(t) < 4:
        return False
    if "→" in text or "->" in text:
        return True
    if " - " in t or "–" in text or "—" in text:
        return True
    route_words = ("от ", "до ", "из ", "с ", "в ", "на ")
    return any(t.startswith(w) or f" {w}" in f" {t}" for w in route_words)


def looks_like_phone(text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    return len(digits) >= 6 and len(digits) <= 15


def format_phone(text: str) -> str:
    digits = re.sub(r"\D", "", text)
    if text.strip().startswith("+") or len(digits) == 11:
        return "+" + digits if text.strip().startswith("+") else digits
    return digits


def order_card(order_id: int, order: dict) -> str:
    phone = order.get("phone")
    extra = f"\n📱 Клиент: {phone}" if phone else ""
    return f"🚖 Заказ №{order_id}\n{order['text']}{extra}"


async def try_edit_drivers_message(order: dict, new_text: str, attachments=None):
    """Пытаемся поправить карточку заказа в чате водителей (если знаем её id)."""
    msg_id = order.get("driver_msg_id")
    if not msg_id:
        return False
    try:
        await bot.edit_message(
            chat_id=DRIVERS_CHAT_ID,
            message_id=msg_id,
            text=new_text,
            attachments=attachments or [],
        )
        return True
    except Exception as e:
        log.warning(f"Не удалось отредактировать карточку заказа: {e}")
        return False


async def cancel_order(order_id: int, order: dict, by_who: str) -> bool:
    """Отменяет заказ: убирает кнопки в чате водителей, уведомляет клиента."""
    if order.get("status") not in ACTIVE_STATUSES:
        return False

    order["status"] = "cancelled"
    order["cancelled_by"] = by_who
    save_orders(orders)

    new_text = (
        f"🚖 Заказ №{order_id}\n{order['text']}\n\n"
        f"❌ Заказ отменён ({by_who})"
    )
    edited = await try_edit_drivers_message(order, new_text)
    if not edited:
        try:
            await bot.send_message(
                chat_id=DRIVERS_CHAT_ID,
                text=f"❌ Заказ №{order_id} отменён ({by_who}).\n{order['text']}",
            )
        except Exception as e:
            log.error(f"Не отправилось уведомление об отмене в чат водителей: {e}")

    client_chat_id = order.get("client_chat_id")
    if client_chat_id:
        try:
            await bot.send_message(
                chat_id=client_chat_id,
                text=f"❌ Ваш заказ №{order_id} отменён ({by_who}).",
            )
        except Exception as e:
            log.error(f"Не удалось уведомить клиента об отмене: {e}")

    log.info(f"Заказ №{order_id} отменён ({by_who})")
    return True


# ---------- Приветствие и команды ----------
@dp.bot_started()
async def on_bot_started(event: BotStarted):
    await bot.send_message(
        chat_id=event.chat_id,
        text=(
            "🚖 Бот такси ДИАС (v3.1) запущен!\n\n"
            "Напиши маршрут: Дом → Аэропорт,\n"
            "потом бот попросит номер телефона клиента.\n"
            "Отменить заказ: напиши «отмена» или /cancel"
        ),
    )


@dp.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    await event.message.answer(
        "🚖 Бот такси ДИАС.\n"
        "1️⃣ Пришли маршрут: Откуда → Куда\n"
        "2️⃣ Укажи номер телефона клиента\n\n"
        "Отмена: «отмена» или /cancel"
    )


@dp.message_created(Command("cancel"))
async def cmd_cancel(event: MessageCreated):
    chat_id = event.message.recipient.chat_id
    drafts.pop(chat_id, None)
    await cancel_client_orders(chat_id, event)


async def cancel_client_orders(chat_id, event):
    """Отменяет все активные заказы этого клиента."""
    my_ids = [
        oid for oid, o in orders.items()
        if o.get("client_chat_id") == chat_id and o.get("status") in ACTIVE_STATUSES
    ]
    if not my_ids:
        await event.message.answer(
            "У тебя нет активных заказов для отмены 🙂"
        )
        return

    for oid in my_ids:
        await cancel_order(oid, orders[oid], by_who="клиентом")

    ids_str = ", ".join(f"№{i}" for i in my_ids)
    await event.message.answer(f"❌ Отменено: {ids_str}")


# ---------- Создание заказа (2 шага: маршрут → телефон) ----------
@dp.message_created(F.message.body.text)
async def on_order_text(event: MessageCreated):
    global order_counter

    chat_id = event.message.recipient.chat_id
    text = (event.message.body.text or "").strip()
    lowered = text.lower()

    if chat_id == DRIVERS_CHAT_ID or text.startswith("/"):
        return

    # --- Отмена по слову ---
    if lowered in CANCEL_WORDS:
        await cancel_client_orders(chat_id, event)
        return

    # --- Шаг 2: ждём номер телефона ---
    if chat_id in drafts:
        draft = drafts[chat_id]
        if time.time() - draft["ts"] > DRAFT_TTL:
            drafts.pop(chat_id, None)
        else:
            if lowered in ("отмена", "cancel", "не надо"):
                drafts.pop(chat_id, None)
                await event.message.answer("❌ Создание заказа отменено.")
                return

            if not looks_like_phone(text):
                await event.message.answer(
                    "🤔 Это не похоже на номер телефона.\n"
                    "Напиши номер цифрами, например: 8 900 123 45 67\n"
                    "(или «отмена», чтобы не создавать заказ)"
                )
                return

            drafts.pop(chat_id, None)
            order_counter += 1
            orders[order_counter] = {
                "text": draft["text"],
                "phone": format_phone(text),
                "status": "waiting",
                "taken_by": None,
                "driver_id": None,
                "client_chat_id": chat_id,
                "driver_msg_id": None,
            }
            save_orders(orders)

            try:
                sent = await bot.send_message(
                    chat_id=DRIVERS_CHAT_ID,
                    text=(
                        f"🚖 НОВЫЙ ЗАКАЗ №{order_counter}\n"
                        f"{draft['text']}\n"
                        f"📱 Клиент: {format_phone(text)}\n\n"
                        f"Жми кнопку:"
                    ),
                    attachments=[kb_accept(order_counter)],
                )
                # Запоминаем id сообщения в чате водителей,
                # чтобы потом уметь убирать кнопки при отмене
                mid = None
                for attr in ("message_id", "id"):
                    v = getattr(sent, attr, None)
                    if v is None:
                        v = getattr(getattr(sent, "body", None), attr, None)
                    if v is not None:
                        mid = v
                        break
                if mid is not None:
                    orders[order_counter]["driver_msg_id"] = mid
                    save_orders(orders)

                await event.message.answer(
                    f"✅ Заказ №{order_counter} отправлен водителям.\n"
                    f"Номер клиента: {format_phone(text)}\n"
                    f"О статусах сообщу здесь. Отмена — напиши «отмена»."
                )
                log.info(f"Заказ №{order_counter} создан: {draft['text']} ({format_phone(text)})")
            except Exception as e:
                log.error(f"Ошибка отправки заказа: {e}")
                del orders[order_counter]
                save_orders(orders)
                await event.message.answer(
                    "⚠️ Не смог отправить заказ в чат водителей. "
                    "Проверь права бота в чате."
                )
            return

    # --- Шаг 1: маршрут ---
    if not looks_like_route(text):
        await event.message.answer(
            "🤔 Похоже, это не адрес.\n\n"
            "Напиши маршрут в формате:\nОткуда → Куда\n\n"
            "Например:\nДекабристов 13 1 в ДК"
        )
        return

    drafts[chat_id] = {"text": text, "ts": time.time()}
    await event.message.answer(
        "📱 Теперь укажи номер телефона клиента\n"
        "(например: 8 900 123 45 67)\n\n"
        "«Отмена» — не создавать заказ."
    )


# ---------- Обработка кнопок ----------
@dp.message_callback()
async def on_callback(event: MessageCallback):
    try:
        payload = getattr(event.callback, "payload", "") or ""
        log.info(f"Получено нажатие: {payload}")

        action, order_id = None, None
        for prefix in ("accept:", "arrived:", "done:", "cancel:"):
            if payload.startswith(prefix):
                action = prefix[:-1]
                try:
                    order_id = int(payload.split(":")[1])
                except (IndexError, ValueError):
                    await event.answer(notification="Ошибка кнопки")
                    return
                break
        else:
            return

        order = orders.get(order_id)
        driver = driver_name_of(event.callback.user)
        driver_id = user_id_of(event.callback.user)

        # --- УСТАРЕВШАЯ КНОПКА: заказа нет в памяти ---
        if not order:
            log.warning(f"Заказ №{order_id} не найден в памяти (кнопка со старого сообщения?)")
            try:
                await event.answer(
                    notification="Заказ устарел — создайте новый",
                    new_text=(
                        f"🚖 Заказ №{order_id} устарел (бот перезапускался).\n"
                        f"Пассажиру нужно создать заказ заново."
                    ),
                    attachments=[],
                )
            except Exception as e:
                log.error(f"Не удалось убрать устаревшую кнопку: {e}")
            return

        # --- Отмена заказа кнопкой в чате водителей ---
        if action == "cancel":
            if order["status"] not in ACTIVE_STATUSES:
                await event.answer(notification="Заказ уже закрыт")
                return
            await event.answer(notification="Отменяю...")
            await cancel_order(order_id, order, by_who=f"водителем {driver}")
            return

        # «Я на месте» и «Выполнен» жмёт только тот водитель, кто принял
        if action != "accept" and order.get("driver_id") not in (None, driver_id):
            await event.answer(notification="Это не твой заказ 🙂")
            return

        if action == "accept":
            if order["status"] != "waiting":
                await event.answer(notification="Заказ уже разобрали")
                return

            order["status"] = "accepted"
            order["taken_by"] = driver
            order["driver_id"] = driver_id

            new_text = (
                f"🚖 Заказ №{order_id}\n{order['text']}\n"
                f"📱 Клиент: {order.get('phone', '—')}\n\n"
                f"🚗 Водитель {driver} в пути"
            )
            new_kb = kb_arrived(order_id)
            client_msg = (
                f"🚕 Твой заказ №{order_id} принят!\n"
                f"Маршрут: {order['text']}\n"
                f"Водитель: {driver}"
            )

        elif action == "arrived":
            if order["status"] != "accepted":
                await event.answer(notification="Сначала прими заказ!")
                return

            order["status"] = "arrived"

            new_text = (
                f"🚖 Заказ №{order_id}\n{order['text']}\n"
                f"📱 Клиент: {order.get('phone', '—')}\n\n"
                f"📍 {driver} на месте, ждёт пассажира"
            )
            new_kb = kb_done(order_id)
            client_msg = f"📍 Водитель {driver} уже на месте (заказ №{order_id}). Ждет вас!"

        elif action == "done":
            if order["status"] == "done":
                await event.answer(notification="Уже завершён")
                return

            order["status"] = "done"

            new_text = (
                f"🚖 Заказ №{order_id}\n{order['text']}\n"
                f"📱 Клиент: {order.get('phone', '—')}\n\n"
                f"✅ Выполнен. Водитель: {driver}"
            )
            new_kb = None
            client_msg = f"🏁 Твой заказ №{order_id} выполнен!\nСпасибо за поездку!"

        # Сохраняем изменения статуса в файл
        save_orders(orders)

        # --- Один вызов: ответ на нажатие + обновление сообщения ---
        try:
            await event.answer(
                notification="Готово!",
                new_text=new_text,
                attachments=[new_kb] if new_kb else [],
            )
            log.info(f"Сообщение заказа №{order_id} обновлено через answer")
        except Exception as e:
            log.error(f"answer не сработал: {e}")
            try:
                await event.message.edit(
                    text=new_text,
                    attachments=[new_kb] if new_kb else [],
                )
                log.info("Сообщение обновлено через edit")
            except Exception as e2:
                log.error(f"edit тоже не сработал: {e2}")
                try:
                    await bot.send_message(
                        chat_id=event.message.recipient.chat_id,
                        text=new_text,
                        attachments=[new_kb] if new_kb else [],
                    )
                except Exception as e3:
                    log.error(f"Новое сообщение не отправилось: {e3}")

        # --- Уведомление клиенту ---
        client_chat_id = order.get("client_chat_id")
        if client_chat_id:
            try:
                await bot.send_message(chat_id=client_chat_id, text=client_msg)
                log.info(f"Уведомление клиенту отправлено (chat_id={client_chat_id})")
            except Exception as e:
                log.error(f"Не удалось отправить уведомление клиенту: {e}")
        else:
            log.warning("chat_id клиента неизвестен")

        log.info(f"Заказ №{order_id}: {action} ({driver})")

    except Exception as outer:
        log.exception(f"ОШИБКА в обработчике кнопки: {outer}")


# ---------- Запуск ----------
async def main():
    log.info("Запуск бота Такси ДИАС (v3.1)...")
    try:
        await bot.delete_webhook()
    except Exception as e:
        log.warning(f"delete_webhook: {e}")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
