"""
Такси ДИАС — бот для MAX (версия 3).

Главное отличие от предыдущих версий:
- обновление сообщения делается через event.answer(new_text=..., attachments=...)
  — это штатный способ maxapi: ответ на нажатие + правка сообщения одним вызовом;
- любые ошибки в обработчике перехватываются и видны в терминале;
- нажатие на устаревшую кнопку убирает её и объясняет, что делать;
- заказы сохраняются в orders.json и переживают перезапуск бота.
"""

import os
import asyncio
import logging
import json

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


# ---------- Клавиатуры ----------
def kb_accept(order_id: int) -> Attachment:
    return Attachment(
        type="inline_keyboard",
        payload=ButtonsPayload(
            buttons=[[CallbackButton(
                text="✅ Принять заказ",
                payload=f"accept:{order_id}",
                intent=Intent.POSITIVE,
            )]]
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


# ---------- Приветствие и команды ----------
@dp.bot_started()
async def on_bot_started(event: BotStarted):
    await bot.send_message(
        chat_id=event.chat_id,
        text=(
            "🚖 Бот такси ДИАС (v3) запущен!\n\n"
            "Напиши маршрут: Дом → Аэропорт"
        ),
    )


@dp.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    await event.message.answer("🚖 Бот такси ДИАС. Пришли маршрут: Откуда → Куда")


# ---------- Создание заказа ----------
@dp.message_created(F.message.body.text)
async def on_order_text(event: MessageCreated):
    global order_counter

    chat_id = event.message.recipient.chat_id
    text = (event.message.body.text or "").strip()

    if chat_id == DRIVERS_CHAT_ID or text.startswith("/"):
        return

    if not looks_like_route(text):
        await event.message.answer(
            "🤔 Похоже, это не адрес.\n\n"
            "Напиши маршрут в формате:\nОткуда → Куда\n\n"
            "Например:\nДекабристов 13 1 в ДК"
        )
        return

    order_counter += 1
    orders[order_counter] = {
        "text": text,
        "status": "waiting",
        "taken_by": None,
        "driver_id": None,
        "client_chat_id": chat_id,
    }
    save_orders(orders)

    try:
        await bot.send_message(
            chat_id=DRIVERS_CHAT_ID,
            text=f"🚖 НОВЫЙ ЗАКАЗ №{order_counter}\n{text}\n\nЖми кнопку:",
            attachments=[kb_accept(order_counter)],
        )
        await event.message.answer(
            f"✅ Заказ №{order_counter} отправлен водителям.\nО статусах сообщу здесь."
        )
        log.info(f"Заказ №{order_counter} создан: {text}")
    except Exception as e:
        log.error(f"Ошибка отправки заказа: {e}")
        await event.message.answer(
            "⚠️ Не смог отправить заказ в чат водителей. Проверь права бота в чате."
        )


# ---------- Обработка кнопок ----------
@dp.message_callback()
async def on_callback(event: MessageCallback):
    try:
        payload = getattr(event.callback, "payload", "") or ""
        log.info(f"Получено нажатие: {payload}")

        action, order_id = None, None
        for prefix in ("accept:", "arrived:", "done:"):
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
                # answer() и отвечает на нажатие, и убирает кнопку
                await event.answer(
                    notification="Заказ устарел — создайте новый",
                    new_text=f"🚖 Заказ №{order_id} устарел (бот перезапускался).\nПассажиру нужно создать заказ заново.",
                    attachments=[],
                )
            except Exception as e:
                log.error(f"Не удалось убрать устаревшую кнопку: {e}")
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

            new_text = f"🚖 Заказ №{order_id}\n{order['text']}\n\n🚗 Водитель {driver} в пути"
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

            new_text = f"🚖 Заказ №{order_id}\n{order['text']}\n\n📍 {driver} на месте, ждёт пассажира"
            new_kb = kb_done(order_id)
            client_msg = f"📍 Водитель {driver} уже на месте (заказ №{order_id}). Ждет вас!"

        elif action == "done":
            if order["status"] == "done":
                await event.answer(notification="Уже завершён")
                return

            order["status"] = "done"

            new_text = f"🚖 Заказ №{order_id}\n{order['text']}\n\n✅ Выполнен. Водитель: {driver}"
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
            # Фолбэк: пробуем edit, потом новое сообщение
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
        # Последний рубеж: любое падение видно в терминале, а не «глотается»
        log.exception(f"ОШИБКА в обработчике кнопки: {outer}")


# ---------- Запуск ----------
async def main():
    log.info("Запуск бота Такси ДИАС (v3)...")
    try:
        await bot.delete_webhook()
    except Exception as e:
        log.warning(f"delete_webhook: {e}")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
