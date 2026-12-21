"""Prepare a single part on an independent SQLite reader, outside the polling loop."""

import asyncio
from contextlib import closing

from aiogram import Bot
from aiogram.types import BufferedInputFile

from sno.domain import Ticket
from sno.export.history import Document, document
from sno.sqlite.database import connect
from sno.sqlite.roles import Directory
from sno.sqlite.tickets import Tickets
from sno.telegram.history import for_delivery


def prepare(path: str, ticket: Ticket, after: int, through: int, part: int) -> Document:
    with closing(connect(path)) as db:
        return document(ticket, Tickets(db).stream(ticket.id, after, through), part)


async def send_export(
    directory: Directory, bot: Bot, chat: int, ticket: int, params: dict
) -> tuple[int, int | None]:
    history = for_delivery(directory, chat, ticket)
    path = directory.db.execute("PRAGMA database_list").fetchone()["file"]
    result = await asyncio.to_thread(prepare, path, history.ticket, **params)
    for_delivery(directory, chat, ticket)
    message = await bot.send_document(
        chat_id=chat,
        document=BufferedInputFile(result.data, filename=result.filename),
        disable_notification=True,
        request_timeout=90,
    )
    return message.message_id, params["after"] + result.continue_by if result.continue_by else None
