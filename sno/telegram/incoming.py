"""One Telegram poller. Bounded workers share one SQLite writer and never await inside transactions."""

import asyncio
import logging
import time
from pathlib import Path
from sqlite3 import Row

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.types import Update

from sno.sqlite.database import set_value, setting, transaction
from sno.telegram.context import queue
from sno.telegram.updates import Receiver

logger = logging.getLogger(__name__)
RETRIES = (2, 8, 30)
WORKERS = 2


class FetchUpdates(TelegramMethod[list[dict]]):
    """Validate individual updates after storage, so one bad message cannot reject the batch."""

    __api_method__ = "getUpdates"
    __returning__ = list[dict]
    offset: int
    timeout: int = 15
    limit: int = 30
    allowed_updates: tuple[str, ...] = ("message", "callback_query")


def chat_id(raw: dict) -> int:
    query = raw.get("callback_query")
    message = query.get("message") if isinstance(query, dict) else raw.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if type(chat_id) is not int or abs(chat_id) >= 2**53:
        return 0
    source = query if isinstance(query, dict) else message
    actor = source.get("from") if isinstance(source, dict) else None
    if chat_id > 0 and (not isinstance(actor, dict) or actor.get("id") != chat_id):
        return 0
    return chat_id


class Incoming:
    def __init__(self, receiver: Receiver, ready_dir: Path | None = None):
        self.ready_dir = ready_dir
        self.receiver = receiver
        self.inbox = receiver.inbox
        self.busy: set[int] = set()
        self.wake = asyncio.Event()

    async def poll(self, bot: Bot, stop: asyncio.Event):
        first = True
        while not stop.is_set():
            request = FetchUpdates(offset=self.inbox.offset(int(time.time())), timeout=0 if first else 15)
            batch = await bot(request, request_timeout=40)
            self.inbox.store([(chat_id(item), item) for item in batch], int(time.time()))
            if first and self.ready_dir:
                (self.ready_dir / "polling").touch()
            first = False
            if batch:
                self.wake.set()
            await asyncio.sleep(0)

    async def work(self, bot: Bot, stop: asyncio.Event):
        while not stop.is_set():
            self.wake.clear()
            if await self.step(bot):
                await asyncio.sleep(0)
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def step(self, bot: Bot) -> bool:
        # The process holds bot.lock. Selection and reservation have no suspension point.
        row = self.inbox.next_ready(int(time.time()), self.busy)
        if row is None:
            return False
        chat = row["chat"]
        self.busy.add(chat)
        try:
            async with asyncio.timeout(60):
                update = Update.model_validate_json(row["payload"], context={"bot": bot})
                await self.receiver.receive(bot, update)
        except Exception as exc:  # noqa: BLE001 - isolate an untrusted update, never cancellation
            self.failure(row, exc, int(time.time()))
        finally:
            self.busy.remove(chat)
        return True

    def failure(self, row: Row, error: Exception, now: int):
        code = getattr(error, "sqlite_errorname", type(error).__name__)
        attempt = row["attempts"]
        delay = RETRIES[attempt] if attempt < len(RETRIES) else None
        if delay and isinstance(error, TelegramRetryAfter):
            delay = max(delay, error.retry_after)
        logger.warning("Update %s attempt %s: %s", row["update_id"], attempt + 1, code)
        receiver = self.receiver
        with transaction(receiver.db):
            if not self.inbox.reject(row, code, now, delay) or delay is not None:
                return
        # A broken outgoing queue must not roll back quarantine.
        with transaction(receiver.db):
            if row["chat"] > 0 and row["chat"] != receiver.owner:
                queue(
                    receiver.outbox,
                    row["chat"],
                    "Не удалось обработать сообщение или нажатие. Откройте /start и повторите действие.",
                )
            if now >= int(setting(receiver.db, "incoming_alert_after", "0")):
                queue(
                    receiver.outbox,
                    receiver.owner,
                    f"⚠️ Не удалось обработать обновление №{row['update_id']} за {attempt + 1} попытки. "
                    f"Ошибка · {code}. Обновление изолировано. За 7 дней — {self.inbox.failures()}.",
                )
                set_value(receiver.db, "incoming_alert_after", now + 300)
