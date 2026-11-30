
import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
PORTALS_KEY = os.getenv("PORTALS_API_KEY", "").strip()

API_URL = "https://portal-market.com/partners/market/actions/"
CONFIG_URL = "https://portal-market.com/partners/market/config"

POLL_SECONDS = 60
DB_PATH = "gift_radar.sqlite3"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("gift-radar")

dp = Dispatcher()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS subscribers (
            chat_id INTEGER PRIMARY KEY
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_actions (
            action_key TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def decimal_value(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def money(value):
    number = decimal_value(value)
    if number is None:
        return "не указана"
    return f"{number:.2f}"


def action_key(action):
    if action.get("id") is not None:
        return str(action["id"])

    nft = action.get("nft") or {}
    return "|".join(map(str, [
        action.get("type", ""),
        action.get("created_at", ""),
        nft.get("id", ""),
        action.get("amount", ""),
    ]))


def get_attributes(nft):
    attrs = nft.get("attributes") or []
    result = {}

    if isinstance(attrs, list):
        for item in attrs:
            if not isinstance(item, dict):
                continue

            name = (
                item.get("type")
                or item.get("trait_type")
                or item.get("name")
                or ""
            )
            value = (
                item.get("value")
                or item.get("name_value")
                or item.get("title")
                or ""
            )

            if name and value:
                result[str(name).lower()] = str(value)

    return result


def find_attribute(attrs, names):
    for name in names:
        for key, value in attrs.items():
            if name in key:
                return value
    return "нет данных"


def format_action(action, config):
    nft = action.get("nft") or {}
    if not isinstance(nft, dict):
        nft = {}

    attrs = get_attributes(nft)

    model = find_attribute(attrs, ["model", "модель"])
    backdrop = find_attribute(attrs, ["backdrop", "фон"])
    symbol = find_attribute(attrs, ["symbol", "pattern", "узор", "символ"])

    number = (
        nft.get("external_collection_number")
        or nft.get("number")
        or "не указан"
    )

    amount = action.get("amount")
    rub_course = decimal_value(config.get("rub_course"))

    price = decimal_value(amount)
    if price is not None and rub_course is not None:
        rub_price = f"{price * rub_course:.2f} ₽"
    else:
        rub_price = "нет курса"

    action_type = action.get("type", "market_action")
    names = {
        "listing": "Новое объявление",
        "price_update": "Изменение цены",
    }

    commission = decimal_value(config.get("commission"))
    commission_text = (
        f"{commission * 100:.2f}%"
        if commission is not None
        else "нет данных"
    )

    lines = [
        f"🎁 {names.get(action_type, action_type)}",
        "",
        f"Модель: {model}",
        f"Фон: {backdrop}",
        f"Узор: {symbol}",
        f"Номер: {number}",
        "",
        "Цены",
        f"Цена объявления: {money(amount)} GRAM",
        f"Цена в рублях: {rub_price}",
        f"Комиссия маркета: {commission_text}",
        "",
        f"Время: {action.get('created_at', 'не указано')}",
    ]

    old_price = action.get("old_price")
    if old_price is not None:
        lines.append(f"Предыдущая цена: {money(old_price)} GRAM")

    link = nft.get("url") or nft.get("link")
    if link:
        lines += ["", f"Открыть объявление: {link}"]

    lines += [
        "",
        "Источник: Portals API",
        "Данные справочные, цены могут измениться."
    ]

    return "\n".join(lines), nft.get("photo_url")


@dp.message(CommandStart())
async def start(message: Message):
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO subscribers(chat_id) VALUES(?)",
            (message.chat.id,)
        )

    await message.answer(
        "🎁 Gift Radar включён!\n\n"
        "Буду отслеживать новые объявления и изменения цен Portals.\n"
        "Команда /status — состояние подписки."
    )


@dp.message(Command("status"))
async def status(message: Message):
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM subscribers WHERE chat_id=?",
            (message.chat.id,)
        ).fetchone()

    await message.answer(
        "Уведомления включены."
        if row else
        "Нажми /start, чтобы включить уведомления."
    )


async def fetch_config(session):
    headers = {"Authorization": f"partners {PORTALS_KEY}"}

    async with session.get(CONFIG_URL, headers=headers) as response:
        response.raise_for_status()
        return await response.json()


async def fetch_actions(session):
    headers = {"Authorization": f"partners {PORTALS_KEY}"}
    params = {
        "limit": 20,
        "sort_by": "created_at desc",
        "action_types": ["listing", "price_update"],
    }

    async with session.get(
        API_URL,
        headers=headers,
        params=params
    ) as response:
        if response.status == 503:
            log.warning("Portals feed temporarily unavailable")
            return None

        if response.status == 429:
            log.warning("Portals rate limit reached")
            return None

        response.raise_for_status()
        payload = await response.json()

        if isinstance(payload, dict):
            return payload.get("actions", [])

        return []


async def poll_loop(bot):
    timeout = aiohttp.ClientTimeout(total=25)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        first_run = True
        config = {}

        while True:
            try:
                config = await fetch_config(session)
                actions = await fetch_actions(session)

                if actions is not None:
                    if first_run:
                        with db() as conn:
                            for action in actions:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO seen_actions
                                    (action_key, first_seen)
                                    VALUES (?, ?)
                                    """,
                                    (
                                        action_key(action),
                                        datetime.now(timezone.utc).isoformat()
                                    )
                                )
                        first_run = False
                        log.info("Initial feed loaded")

                    else:
                        new_actions = []

                        with db() as conn:
                            for action in reversed(actions):
                                key = action_key(action)

                                cur = conn.execute(
                                    """
                                    INSERT OR IGNORE INTO seen_actions
                                    (action_key, first_seen)
                                    VALUES (?, ?)
                                    """,
                                    (
                                        key,
                                        datetime.now(timezone.utc).isoformat()
                                    )
                                )

                                if cur.rowcount == 1:
                                    new_actions.append(action)

                            chats = [
                                row[0] for row in conn.execute(
                                    "SELECT chat_id FROM subscribers"
                                ).fetchall()
                            ]

                        for action in new_actions:
                            text, photo = format_action(action, config)

                            for chat_id in chats:
                                try:
                                    if photo:
                                        await bot.send_photo(
                                            chat_id,
                                            photo=photo,
                                            caption=text[:1024]
                                        )
                                    else:
                                        await bot.send_message(
                                            chat_id,
                                            text[:4000]
                                        )
                                except Exception:
                                    log.exception(
                                        "Could not send notification"
                                    )

            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Polling error")

            await asyncio.sleep(max(POLL_SECONDS, 15))


async def main():
    if not BOT_TOKEN or not PORTALS_KEY:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or PORTALS_API_KEY"
        )

    bot = Bot(BOT_TOKEN)
    task = asyncio.create_task(poll_loop(bot))

    try:
        log.info("Starting Gift Radar")
        await dp.start_polling(bot)
    finally:
        task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
