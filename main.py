"""Run a single aiogram receiver and the durable delivery worker."""

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import sqlite3
import time
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from sno.application.access import Role
from sno.legacy.runtime import VersionedReceiver
from sno.legacy.store import migrated
from sno.sqlite.commands import CommandScopes
from sno.sqlite.database import backup, connect, initialize, set_value, setting
from sno.storage import measure
from sno.telegram.api import NETWORK_ERRORS
from sno.telegram.commands import CommandMenus
from sno.telegram.delivery import sender
from sno.telegram.storage import check_storage
from sno.telegram.updates import Receiver

logger = logging.getLogger(__name__)


async def pause(stop, seconds):
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def snapshots(db, directory, receiver, stop):
    while not stop.is_set():
        try:
            check_storage(db, receiver.directory.ids(Role.ADMIN), measure(db))
        except (sqlite3.Error, OSError) as exc:
            logger.error("Storage check failed: %s", type(exc).__name__)
        try:
            if time.time() - int(setting(db, "backup", "0")) >= 86400:
                await asyncio.to_thread(backup, directory)
                set_value(db, "backup", int(time.time()))
                logger.info("Snapshot saved and verified")
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.error("Backup failed: %s", type(exc).__name__)
        await pause(stop, 300)


async def poll(receiver: Receiver, bot: Bot, stop: asyncio.Event):
    failures = 0
    while not stop.is_set():
        try:
            updates = await bot.get_updates(
                offset=receiver.offset(),
                timeout=15,
                limit=30,
                allowed_updates=["message", "callback_query"],
                request_timeout=40,
            )
            for update in updates:
                if stop.is_set():
                    break
                await receiver.receive(bot, update)
            set_value(receiver.db, "poll", int(time.time()))
            failures = 0
        except (*NETWORK_ERRORS, sqlite3.Error, OSError) as exc:
            failures += 1
            logger.error("Poll failed: %s", getattr(exc, "sqlite_errorname", type(exc).__name__))
            delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else min(30, 2 ** min(failures, 5))
            await pause(stop, delay)


async def run(bot: Bot, directory: Path, team: int, admins: set[int], owner: int):
    me = await bot.get_me()
    if me.id != int(os.environ["EXPECTED_BOT_ID"]) or (await bot.get_webhook_info()).url:
        raise ValueError("Wrong bot or active webhook")
    member = await bot.get_chat_member(chat_id=team, user_id=me.id)
    if member.status not in ("member", "administrator", "creator"):
        raise ValueError("Bot is not a member of the configured team")
    with contextlib.closing(connect(directory / "sno.sqlite")) as db:
        initialize(db, me.id, team)
        receiver = VersionedReceiver(
            db, team, admins, me.username or "", directory, owner, os.getenv("OWNER_CONTACT", "")
        )
        menus = CommandMenus(CommandScopes(db), team, admins, owner)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        logger.info(
            "@%s started with aiogram long polling (%s)", me.username, "modern" if migrated(db) else "legacy"
        )
        async with asyncio.TaskGroup() as group:
            if receiver.migration:
                group.create_task(receiver.migration.run(stop))
                group.create_task(receiver.timers(stop))
            group.create_task(menus.run(bot, stop))
            group.create_task(sender(db, bot, team, stop))
            group.create_task(snapshots(db, directory, receiver, stop))
            group.create_task(poll(receiver, bot, stop))


async def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    directory = Path(os.getenv("DATA_DIR", "data"))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    team = int(os.environ["TEAM_CHAT_ID"])
    admins = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
    token = os.environ.get("BOT_TOKEN") or Path(os.environ["TOKEN_FILE"]).read_text().strip()
    if not admins or min(admins) <= 0 or team >= 0:
        raise ValueError("Check TEAM_CHAT_ID and ADMIN_IDS")
    owner = int(os.environ.get("OWNER_ID") or (next(iter(admins)) if len(admins) == 1 else 0))
    with (directory / "bot.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        async with Bot(token) as bot:
            await run(bot, directory, team, admins, owner)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (*NETWORK_ERRORS, sqlite3.Error, ValueError, KeyError) as error:
        logger.error("Startup failed: %s", type(error).__name__)
        raise SystemExit(1) from None
