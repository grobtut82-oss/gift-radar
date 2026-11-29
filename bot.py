import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
PORTALS_KEY = os.getenv("PORTALS_API_KEY", "").strip()
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "20"))
API_URL = "https://portal-market.com/partners/market/actions/"
DB_PATH = os.getenv("DB_PATH", "gift_radar.sqlite3")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("gift-radar")

bot = Bot(BOT_TOKEN)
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


def action_key(action):
    # Prefer the marketplace action ID; otherwise create a stable fallback.
    if action.get("id") is not None:
        return str(action["id"])
    nft = action.get("nft") or {}
    parts = [
        action.get("type", ""),
        action.get("created_at", ""),
        nft.get("id", ""),
        action.get("amount", ""),
    ]
    return "|".join(map(str, parts))


def attr_text(nft):
    attrs = nft.get("attributes") or []
    found = []
    if isinstance(attrs, list):
        for item in attrs:
            if not isinstance(item, dict):
                continue
            kind = item.get("type") or item.get("trait_type") or item.get("name") or "Атрибут"
            value = item.get("value") or item.get("name_value") or item.get("title") or ""
            if value:
                found.append(f"{kind}: {value}")
    return "\n".join(found[:6]) or "Атрибуты не переданы API"


def safe_decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def format_action(action):
    nft = action.get("nft") or {}
    action_type = action.get("type", "market_action")
    type_names = {
        "listing": "Новое объявление",
        "price_update": "Изменение цены",
        "purchase": "Покупка",
        "offer": "Предложение",
        "delist": "Снятие с продажи",
    }
    name = nft.get("name") or nft.get("title") or "Telegram-подарок"
    number = nft.get("external_collection_number") or nft.get("number")
    amount = action.get("amount") or nft.get("price")
    price = f"{amount} GRAM" if amount is not None else "не указана"
    when = action.get("created_at") or "время не передано"
    link = nft.get("url") or nft.get("link")
    lines = [
        f"🎁 {type_names.get(action_type, action_type)}",
        f"Подарок: {name}" + (f" #{number}" if number else ""),
        f"Цена события: {price}",
        f"Время: {when}",
        "",
        attr_text(nft),
    ]
    if link:
        lines += ["", f"Ссылка: {link}"]
    lines += ["", "Источник: Portals API. Цена — данные объявления/события, не рекомендация к покупке."]
    return "\n".join(lines)


@dp.message(CommandStart())
async def start(message: Message):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO subscribers(chat_id) VALUES(?)",
                     (message.chat.id,))
    await message.answer(
        "Gift Radar включён.\n"
        "Я буду присылать новые объявления и изменения в ленте Portals.\n"
        "Команда /status покажет состояние подписки."
    )


@dp.message(lambda m: m.text == "/status")
async def status(message: Message):
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM subscribers WHERE chat_id=?", (message.chat.id,)
        ).fetchone()
    await message.answer("Уведомления включены." if row else "Нажми /start, чтобы включить уведомления.")


async def fetch_actions(session):
    headers = {"Authorization": f"partners {PORTALS_KEY}"}
    params = {"limit": 20, "sort_by": "created_at desc"}
    async with session.get(API_URL, headers=headers, params=params) as response:
        if response.status == 503:
            log.warning("Portals market feed temporarily unavailable (503)")
            return []
        if response.status == 429:
            log.warning("Portals rate limit reached (429)")
            return []
        response.raise_for_status()
        payload = await response.json()
        return payload.get("actions", []) if isinstance(payload, dict) else []


async def poll_loop():
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        first_run = True
        while True:
            try:
                actions = await fetch_actions(session)
                # Old events are marked as seen at startup to avoid a notification flood.
                if first_run:
                    with db() as conn:
                        for action in actions:
                            conn.execute(
                                "INSERT OR IGNORE INTO seen_actions(action_key, first_seen) VALUES(?, ?)",
                                (action_key(action), datetime.now(timezone.utc).isoformat())
                            )
                    first_run = False
                else:
                    new_actions = []
                    with db() as conn:
                        for action in reversed(actions):
                            key = action_key(action)
                            cur = conn.execute(
                                "INSERT OR IGNORE INTO seen_actions(action_key, first_seen) VALUES(?, ?)",
                                (key, datetime.now(timezone.utc).isoformat())
                            )
                            if cur.rowcount == 1:
                                new_actions.append(action)

                        chats = [r[0] for r in conn.execute("SELECT chat_id FROM subscribers").fetchall()]

                    # Only notify on listing/price changes by default; other actions remain in the feed.
                    for action in new_actions:
                        if action.get("type") not in {"listing", "price_update"}:
                            continue
                        text = format_action(action)
                        for chat_id in chats:
                            try:
                                await bot.send_message(chat_id, text)
                            except Exception:
                                log.exception("Could not send message to chat %s", chat_id)

            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Polling error")
            await asyncio.sleep(max(POLL_SECONDS, 15))


async def main():
    if not BOT_TOKEN or not PORTALS_KEY:
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN and PORTALS_API_KEY in .env before starting."
        )
    asyncio.create_task(poll_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
