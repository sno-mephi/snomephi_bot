"""One Telegram offset and one receiver across both sides of the migration."""

import asyncio
import contextlib
import logging
import re
import sqlite3
import time
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import File, Update

from sno.domain import AccessDenied, Unavailable
from sno.legacy import bridge
from sno.legacy.alerts import scheduled
from sno.legacy.interaction import QUESTION_MEDIA, Interaction
from sno.legacy.migration import Migration
from sno.legacy.store import Collections, migrated
from sno.sqlite.audit import record
from sno.sqlite.database import backup, set_value, setting, transaction
from sno.telegram.api import NETWORK_ERRORS
from sno.telegram.content import TooLarge, content, download, download_file
from sno.telegram.context import denial, queue
from sno.telegram.limits import TelegramLimitError, validate
from sno.telegram.updates import Receiver

logger = logging.getLogger(__name__)


class VersionedReceiver(Receiver):
    def __init__(
        self, db, team: int, admins: set[int], username: str, directory: Path, owner: int, contact: str = ""
    ):
        if owner <= 0 or owner not in admins:
            raise ValueError("OWNER_ID must identify an administrator")
        legacy = not migrated(db)
        super().__init__(db, team, admins, username, owner, contact, legacy=legacy)
        self.data = directory
        self.open = asyncio.Event()
        self.open.set()
        self.drained = asyncio.Event()
        self.drained.set()
        self.active = 0
        self.migration = None
        if legacy:
            store = Collections(db, directory, owner)
            self.migration = Migration(store, owner)

    async def transitions(self, stop: asyncio.Event):
        while not stop.is_set():
            if self.migration and not migrated(self.db):
                await self.migration.run(stop)
                continue
            try:
                await self.maintain()
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                logger.error("Legacy snapshot failed: %s", type(exc).__name__)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=bridge.INTERVAL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)

    async def maintain(self):
        if not migrated(self.db):
            return
        now = int(time.time())
        if not bridge.available(self.db, now):
            if setting(self.db, "rollback_closed") != "1":
                with transaction(self.db):
                    set_value(self.db, "rollback_closed", 1)
                    if setting(self.db, "rollback_requested") == "1":
                        queue(self.outbox, self.owner, "Срок возврата истёк. Работает новая версия.")
                    set_value(self.db, "rollback_requested", 0)
            return
        if setting(self.db, "rollback_requested") == "1":
            # Never replay a confirmation when restoring the pre-switch backup.
            set_value(self.db, "rollback_requested", 0)
            try:
                await self.rollback()
            except Exception as exc:  # noqa: BLE001 - any failed check keeps the new mode
                logger.error("Rollback cancelled: %s", type(exc).__name__)
                record(self.db, now, self.owner, "rollback", outcome="failed")
                queue(
                    self.outbox,
                    self.owner,
                    "Возврат отменён. Не удалось завершить проверку в срок. Работает новая версия. Проверьте /admin.",
                )
        elif now - int(setting(self.db, "mirror_time", "0")) >= bridge.INTERVAL:
            await asyncio.to_thread(bridge.synchronize, self.data, self.owner)
            set_value(self.db, "mirror_time", now)

    async def rollback(self):
        await asyncio.to_thread(backup, self.data)
        self.open.clear()
        try:
            await self.drained.wait()
            snapshot = await asyncio.to_thread(bridge.synchronize, self.data, self.owner)
            with transaction(self.db):
                store = Collections(self.db, self.data, self.owner, snapshot)
                migration = Migration(store, self.owner)
                if not bridge.available(self.db, int(time.time())):
                    raise TimeoutError
                self.db.execute("UPDATE people SET state='' WHERE state<>''")
                self.db.execute("UPDATE queue SET status='skipped' WHERE method='screen' AND status='ready'")
                set_value(self.db, "migration", "rollback")
                set_value(self.db, "bridge_return", 1)
                set_value(self.db, "mirror_time", int(time.time()))
                record(self.db, int(time.time()), self.owner, "rollback")
                queue(
                    self.outbox,
                    self.owner,
                    "Старая версия включена. Откройте /start. Вернуться к новой — /migrate.",
                )
            self.migration = migration
        finally:
            self.open.set()

    async def timers(self, stop: asyncio.Event):
        while not stop.is_set():
            if self.migration and not migrated(self.db):
                self.release_timers(self.migration.source)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=5)

    @staticmethod
    def release_timers(store: Collections):
        try:
            scheduled(store, int(time.time()))
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            logger.error("Timer not released: %s", type(exc).__name__)

    async def dispatch(self, bot: Bot, update: Update):
        while not self.open.is_set():
            await self.open.wait()
        self.drained.clear()
        self.active += 1
        try:
            await self.route(bot, update)
        finally:
            self.active -= 1
            if not self.active:
                self.drained.set()

    async def route(self, bot: Bot, update: Update):
        msg = update.message
        if msg and msg.text and re.fullmatch(r"/migrate(?:@\w+)?(?:\s.*)?", msg.text.strip(), re.IGNORECASE):
            with transaction(self.db):
                if (
                    msg.from_user
                    and msg.chat.id == msg.from_user.id == self.owner
                    and msg.chat.type == "private"
                    and msg.text.strip().lower() in ("/migrate", f"/migrate@{self.username}")
                ):
                    self.remember_owner(msg.from_user)
                    text = (
                        self.migration.request()
                        if self.migration
                        else "Миграция уже завершена. Новая версия запущена."
                    )
                    queue(self.outbox, self.owner, text)
                elif migrated(self.db) and msg.from_user and msg.chat.id == msg.from_user.id != self.owner:
                    queue(
                        self.outbox,
                        msg.chat.id,
                        denial(self.owner_contact()),
                    )
                self.acknowledge(update)
            return
        if self.migration:
            async with self.migration.lock:
                if not migrated(self.db):
                    return await self.legacy(bot, update, self.migration.source)
            with transaction(self.db):
                self.reconcile_dialogs()
            self.migration = None
        await super().dispatch(bot, update)

    async def legacy(self, bot: Bot, update: Update, store: Collections):
        query = update.callback_query
        msg = query.message if query else update.message
        actor = query.from_user if query else update.message.from_user if update.message else None
        if (
            not actor
            or actor.is_bot
            or not msg
            or not (
                (msg.chat.type == "private" and msg.chat.id == actor.id)
                or (query and msg.chat.id == self.team)
            )
        ):
            with transaction(self.db):
                self.acknowledge(update)
            return
        uid = actor.id
        view = Interaction(store, self.team, self.owner, self.username, uid)
        body = content(update.message) if update.message else None
        if query and msg.chat.id == uid:
            body = view.pending_media(query.data or "")
        file = blob = None
        if body:
            try:
                validate(body)
            except TelegramLimitError as exc:
                with transaction(self.db):
                    view.say(str(exc))
                    self.acknowledge(update)
                return
        attachment = bool(body and (query or view.accepts_attachment(body)))
        if body and attachment:
            file = self.files.find(body["uid"])
            if not file:
                try:
                    if update.message:
                        blob = await download(bot, update.message)
                    else:
                        kind = next(key for key in QUESTION_MEDIA if key in body)
                        item = File(file_id=body[kind], file_unique_id=body["uid"])
                        blob = await download_file(bot, item)
                except (TooLarge, TelegramBadRequest, TelegramEntityTooLarge):
                    blob = None
        try:
            with store.change():
                self.remember_owner(actor)
                if body and blob:
                    file = self.files.save(body["uid"], blob)
                if query:
                    view.callback(query.data or "", msg.chat.id, msg.message_id, file)
                else:
                    if attachment and not file:
                        view.say("Не удалось сохранить файл. Пришлите документ до 20 МБ.")
                    else:
                        view.message(body or {}, file, msg.message_id)
                if store.returning and msg.chat.id == uid:
                    view.sync_profile()
                self.acknowledge(update)
        except (AccessDenied, Unavailable, KeyError, ValueError, IndexError, TypeError, OverflowError) as exc:
            logger.warning("Unsupported legacy action: %s", type(exc).__name__)
            with transaction(self.db):
                if not query:
                    view.say(
                        str(exc)
                        if isinstance(exc, TelegramLimitError)
                        else "Действие недоступно. Откройте /start."
                    )
                self.acknowledge(update)
        if query:
            with contextlib.suppress(*NETWORK_ERRORS):
                await bot.answer_callback_query(query.id)
