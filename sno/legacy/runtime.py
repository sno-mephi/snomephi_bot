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
from aiogram.types import Update

from sno.domain import AccessDenied, Unavailable
from sno.legacy.alerts import scheduled
from sno.legacy.interaction import Interaction
from sno.legacy.migration import Migration
from sno.legacy.store import Collections, migrated
from sno.sqlite.database import transaction
from sno.telegram.api import NETWORK_ERRORS
from sno.telegram.content import TooLarge, content, download
from sno.telegram.context import denial, queue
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
        self.migration = None
        if legacy:
            store = Collections(db, directory, owner)
            self.migration = Migration(store, owner)

    async def timers(self, stop: asyncio.Event):
        while self.migration and not stop.is_set() and not migrated(self.db):
            try:
                scheduled(self.migration.source, int(time.time()))
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                logger.error("Timer not released: %s", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=5)

    async def receive(self, bot: Bot, update: Update):
        if update.update_id < self.offset():
            return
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
        await super().receive(bot, update)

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
        file = blob = None
        attachment = bool(body and view.accepts_attachment(body))
        if update.message and body and attachment:
            file = self.files.find(body["uid"])
            if not file:
                try:
                    blob = await download(bot, update.message)
                except (TooLarge, TelegramBadRequest, TelegramEntityTooLarge):
                    blob = None
        try:
            with store.change():
                self.remember_owner(actor)
                if query:
                    view.callback(query.data or "", msg.chat.id, msg.message_id)
                else:
                    if body and blob:
                        file = self.files.save(body["uid"], blob)
                    if attachment and not file:
                        view.say("Не удалось сохранить файл. Пришлите документ до 20 МБ.")
                    else:
                        view.message(body or {}, file, msg.message_id)
                self.acknowledge(update)
        except (AccessDenied, Unavailable, KeyError, ValueError, IndexError, TypeError, OverflowError) as exc:
            logger.warning("Unsupported legacy action: %s", type(exc).__name__)
            with transaction(self.db):
                if not query:
                    view.say("Действие недоступно. Откройте /start.")
                self.acknowledge(update)
        if query:
            with contextlib.suppress(*NETWORK_ERRORS):
                await bot.answer_callback_query(query.id)
