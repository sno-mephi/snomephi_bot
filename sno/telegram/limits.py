"""Limits on the Bot API methods used by both interfaces."""

import math
import re
import time
from html import unescape
from sqlite3 import Connection

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter
from aiolimiter import AsyncLimiter

from sno.sqlite.database import set_value, setting

PRIVATE = 1.05
GROUP = 3.1
GLOBAL = 0.05
FIELDS = {
    "text",
    "caption",
    "entities",
    "caption_entities",
    "parse_mode",
    "reply_markup",
    "question",
    "options",
    "description",
    "explanation",
    "vcard",
    "commands",
}


class TelegramLimitError(ValueError):
    pass


def check_callback(value: str):
    if not 1 <= len(value.encode()) <= 64:
        raise TelegramLimitError("Некорректная кнопка. Откройте /start.")


def visible(text: str, mode) -> str:
    return unescape(re.sub(r"<[^>]*>", "", text)) if mode == "HTML" else text


def validate(body: dict):
    for key, limit, field in (("text", 4096, "entities"), ("caption", 1024, "caption_entities")):
        if key not in body:
            continue
        text = visible(body[key], body.get("parse_mode"))
        if key == "text" and not 1 <= len(text) <= limit:
            raise TelegramLimitError("Текст должен содержать от 1 до 4096 символов. Разделите сообщение.")
        if len(text) > limit:
            raise TelegramLimitError("Подпись длиннее 1024 символов. Пришлите текст отдельно.")
        if entities := body.get(field):
            offsets = {0}
            units = 0
            for char in text:
                units += 2 if ord(char) > 0xFFFF else 1
                offsets.add(units)
            for entity in entities:
                start, size = entity["offset"], entity["length"]
                if size <= 0 or start not in offsets or start + size not in offsets:
                    raise TelegramLimitError("Ошибка форматирования. Пришлите текст без оформления.")
    for row in body.get("reply_markup", {}).get("inline_keyboard", []):
        for button in row:
            if "callback_data" in button:
                check_callback(button["callback_data"])
    if "question" in body:
        options = body["options"]
        explanation = body.get("explanation", "")
        if (
            not 1 <= len(body["question"]) <= 300
            or not 1 <= len(options) <= 12
            or any(not 1 <= len(opt["text"]) <= 100 for opt in options)
            or len(body.get("description", "")) > 1024
            or len(explanation) > 200
            or explanation.count("\n") > 2
        ):
            raise TelegramLimitError("Опрос не помещается в лимиты Telegram. Пришлите ссылку или скриншот.")
    if len(body.get("vcard", "").encode()) > 2048:
        raise TelegramLimitError("Карточка контакта больше 2048 байт. Пришлите номер текстом.")
    if "commands" in body:
        commands = body["commands"]
        if len(commands) > 100 or any(
            not re.fullmatch("[a-z0-9_]{1,32}", c["command"]) or not 1 <= len(c["description"]) <= 256
            for c in commands
        ):
            raise TelegramLimitError("Некорректное меню команд.")


class Traffic(BaseRequestMiddleware):
    """One instance per bot. Only the single outbox sender writes to chats."""

    def __init__(self, db: Connection):
        self.db = db
        self.global_limit = AsyncLimiter(1, GLOBAL)
        self.menus = AsyncLimiter(1, 0.2)
        self.chats: dict[int, AsyncLimiter] = {}
        self.until = float(setting(db, "telegram_pause", "0"))
        # Allow the previous process's last group send to age out.
        self.start = time.monotonic() + GROUP

    def ready(self, chat: int) -> bool:
        return (
            time.time() >= self.until
            and time.monotonic() >= self.start
            and (chat not in self.chats or self.chats[chat].has_capacity())
        )

    async def throttle(self, chat: int, method):
        if len(self.chats) > 80:
            self.chats = {cid: gate for cid, gate in self.chats.items() if not gate.has_capacity()}
        if chat not in self.chats:
            self.chats[chat] = AsyncLimiter(1, GROUP if chat < 0 else PRIVATE)
        gate = self.chats[chat]
        # The sender skips busy chats. A fallback send within the same job can still have to wait.
        if gate.has_capacity():
            await self.global_limit.acquire()
            await gate.acquire()
        else:
            await gate.acquire()
            await self.global_limit.acquire()
        delay = self.until - time.time()
        if delay > 0:
            raise TelegramRetryAfter(method, "Waiting for Telegram", math.ceil(delay))

    async def __call__(self, make_request, bot, method):
        name = method.__api_method__
        if name == "answerCallbackQuery":
            if method.text:
                method.text = method.text[:200]
        elif name in ("setMyCommands", "deleteMyCommands"):
            validate(method.model_dump(include=FIELDS, exclude_none=True))
            await self.menus.acquire()
        elif name.startswith(("send", "copy", "edit", "deleteMessage")):
            validate(method.model_dump(include=FIELDS, exclude_none=True))
            await self.throttle(int(method.chat_id), method)
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                self.until = max(self.until, time.time() + exc.retry_after + 0.1)
                set_value(self.db, "telegram_pause", self.until)
                raise
        return await make_request(bot, method)
