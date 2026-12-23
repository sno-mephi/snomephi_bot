"""Synchronize Telegram's slash menu separately from correspondence and screen delivery."""

import asyncio
import logging
import sqlite3
import time

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
)

from sno.application.access import Access, Role
from sno.application.commands import HOME, menu_for
from sno.legacy import bridge
from sno.legacy.store import migrated
from sno.sqlite.commands import CommandScopes
from sno.sqlite.database import set_value, setting
from sno.telegram.api import NETWORK_ERRORS

logger = logging.getLogger(__name__)
LABELS = {
    "start": "Перезагрузка бота",
    "help": "Справка",
    "rollback": "Вернуться к старой версии",
    "migrate": "Перенести данные и включить новую версию",
    "ask": "Задать вопрос",
    "my": "Мои обращения",
    "week": "Афиша недели",
    "news": "Новости СНО",
    "subscriptions": "Подписки",
    "name": "Имя и подпись к вопросам",
    "menu": "Главное меню",
    "chat": "Вернуться в диалог",
    "pause": "Поставить диалог на паузу",
    "end": "Завершить диалог",
    "team": "Управлять командой",
    "admin": "Редакция СНО",
    "post": "Создать пост",
    "drafts": "Мои черновики постов",
    "stats": "Отчёты и статистика СНО",
    "preview": "Предпросмотр черновика",
    "cancel": "Выйти из текущего действия",
    "inbox": "Открытые обращения",
}


def commands(keys: tuple[str, ...]):
    return [BotCommand(command=key, description=LABELS[key]) for key in keys]


class CommandMenus:
    def __init__(
        self,
        store: CommandScopes,
        team: int,
        admins: set[int],
        owner: int | None = None,
        *,
        channel: bool = False,
    ):
        self.channel = channel
        self.versioned = owner is not None
        self.store = store
        self.team = team
        self.admins = admins
        self.owner = owner or (next(iter(admins)) if len(admins) == 1 else 0)
        self.applied: dict[int, tuple[str, ...]] = {}
        self.retry_at: dict[int, int] = {}
        self.throttled_until = int(setting(store.db, "commands_pause", "0"))

    async def apply(self, bot: Bot, chat: int, keys: tuple[str, ...]):
        if chat == 0:
            await bot.set_my_commands(commands(keys), scope=BotCommandScopeAllPrivateChats())
        elif not keys:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=chat))
            if chat > 0:
                self.store.forget(chat)
        elif keys == HOME:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=chat))
            self.store.forget(chat)
            self.applied.pop(chat, None)
            return
        else:
            if chat > 0 and "migrate" not in keys:
                self.store.track(chat)
            await bot.set_my_commands(commands(keys), scope=BotCommandScopeChat(chat_id=chat))
        self.applied[chat] = keys

    def changes(self, now: int):
        if self.versioned and not migrated(self.store.db):
            basic = ("start", "help")
            for chat, keys in ((0, basic), (self.team, ()), (self.owner, basic + ("migrate",))):
                if self.channel and chat == self.team:
                    continue
                if self.applied.get(chat) != keys:
                    yield chat, keys
            for row in self.store.candidates(self.admins):
                if row["managed"] and row["id"] != self.owner:
                    yield row["id"], ()
            return
        if self.applied.get(0) != HOME:
            yield 0, HOME
        if not self.channel and self.applied.get(self.team) != ("inbox",):
            yield self.team, ("inbox",)
        for row in self.store.candidates(self.admins):
            chat = row["id"]
            keys = menu_for(
                row["state"],
                access=Access(Role.OWNER if chat == self.owner else Role(row["roles"])),
                dialog=bool(row["dialog"]),
                now=now,
            )
            if (
                self.versioned
                and chat == self.owner
                and "admin" in keys
                and bridge.available(self.store.db, now)
            ):
                keys += ("rollback",)
            if keys == HOME and not row["managed"]:
                continue
            if self.applied.get(chat) != keys:
                yield chat, keys

    async def sync(self, bot: Bot, now: int):
        if now < self.throttled_until:
            return
        for chat, keys in self.changes(now):
            if now < self.retry_at.get(chat, 0):
                continue
            try:
                await self.apply(bot, chat, keys)
            except TelegramRetryAfter as exc:
                self.throttled_until = max(now, int(time.time())) + exc.retry_after + 1
                set_value(self.store.db, "commands_pause", self.throttled_until)
                return
            except NETWORK_ERRORS as exc:
                # The server may have applied the change before a timeout.
                self.applied.pop(chat, None)
                logger.warning("Cannot update command menu: %s", type(exc).__name__)
                self.retry_at[chat] = now + 30
            else:
                self.retry_at.pop(chat, None)

    async def run(self, bot: Bot, stop: asyncio.Event):
        while not stop.is_set():
            try:
                await self.sync(bot, int(time.time()))
            except sqlite3.Error:
                logger.exception("Cannot read command menu state")
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.75)
            except TimeoutError:
                pass
