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
from sno.telegram.delivery import scheduler, sender
from sno.telegram.incoming import WORKERS, Incoming
from sno.telegram.limits import Traffic
from sno.telegram.storage import check_storage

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


async def supervise(stop: asyncio.Event, work, *args, **kwargs):
    """Restart only the failed loop. Never log Telegram payloads, tokens or exception messages."""
    delay = 1
    while not stop.is_set():
        started = time.monotonic()
        try:
            await work(*args, stop, **kwargs)
            return
        except Exception as exc:  # noqa: BLE001 - supervise one independent background loop
            if time.monotonic() - started > 60:
                delay = 1
            delay = min(30, delay * 2)
            wait = max(delay, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else delay
            logger.error(
                "%s failed: %s. Retry in %ss",
                work.__qualname__,
                getattr(exc, "sqlite_errorname", type(exc).__name__),
                wait,
            )
            await pause(stop, wait)


async def claim_polling(lock, ready_dir: Path | None):
    """Warm the replacement first. Only the lock holder may open SQLite or fetch updates."""
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if not ready_dir:
            raise
        (ready_dir / "standby").touch()
        async with asyncio.timeout(120):
            while True:
                await asyncio.sleep(0.1)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    continue


async def run(bot: Bot, directory: Path, team: int, admins: set[int], owner: int, lock):
    me = await bot.get_me()
    if me.id != int(os.environ["EXPECTED_BOT_ID"]) or (await bot.get_webhook_info()).url:
        raise ValueError("Wrong bot or active webhook")
    channel = (await bot.get_chat(team)).type == "channel"
    member = await bot.get_chat_member(chat_id=team, user_id=me.id)
    if member.status not in ("member", "administrator", "creator"):
        raise ValueError("Bot is not a member of the configured team")
    ready_dir = Path("/run/sno") if os.getenv("SNO_WARM_START") == "1" else None
    if ready_dir and not (directory / "sno.sqlite").is_file():
        raise ValueError("Missing production database")
    await claim_polling(lock, ready_dir)
    with contextlib.closing(connect(directory / "sno.sqlite")) as db:
        if ready_dir and (setting(db, "bot") != str(me.id) or setting(db, "team") != str(team)):
            raise ValueError("Wrong production database")
        initialize(db, me.id, team)
        # Keep a competing writer from blocking the entire asyncio event loop for 30 seconds.
        db.execute("PRAGMA busy_timeout=250")
        receiver = VersionedReceiver(
            db, team, admins, me.username or "", directory, owner, os.getenv("OWNER_CONTACT", "")
        )
        menus = CommandMenus(CommandScopes(db), team, admins, owner, channel=channel)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        logger.info(
            "@%s started with aiogram long polling (%s)", me.username, "modern" if migrated(db) else "legacy"
        )
        traffic = Traffic(db)
        bot.session.middleware(traffic)
        incoming = Incoming(receiver, ready_dir)
        async with asyncio.TaskGroup() as group:
            group.create_task(supervise(stop, receiver.transitions))
            group.create_task(supervise(stop, receiver.timers))
            group.create_task(supervise(stop, menus.run, bot))
            group.create_task(supervise(stop, sender, db, bot, team, traffic, owner=owner))
            group.create_task(supervise(stop, scheduler, db, gate=receiver.open))
            group.create_task(supervise(stop, snapshots, db, directory, receiver))
            poller = group.create_task(supervise(stop, incoming.poll, bot))
            for _ in range(WORKERS):
                group.create_task(supervise(stop, incoming.work, bot))
            await stop.wait()
            # Telegram retains unacknowledged updates. Let workers finish their current commits.
            poller.cancel()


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
        async with Bot(token) as bot:
            await run(bot, directory, team, admins, owner, lock)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (*NETWORK_ERRORS, sqlite3.Error, ValueError, KeyError) as error:
        logger.error("Startup failed: %s", type(error).__name__)
        raise SystemExit(1) from None
