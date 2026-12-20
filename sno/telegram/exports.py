"""Prepare a single part on an independent SQLite reader, outside the polling loop."""

import asyncio
from contextlib import closing

from aiogram import Bot
from aiogram.types import BufferedInputFile

from sno.application.history import History
from sno.export.history import Document, document
from sno.sqlite.database import connect
from sno.sqlite.tickets import Tickets


def prepare(path: str, chat: int, team: int, number: int, after: int, through: int, part: int) -> Document:
    with closing(connect(path)) as db:
        tickets = Tickets(db)
        history = History.open(tickets, number, reader=chat, team=team)
        return document(history.ticket, tickets.stream(number, after, through), part)


async def send_export(
    db, bot: Bot, chat: int, team: int, ticket: int, params: dict
) -> tuple[int, int | None]:
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    result = await asyncio.to_thread(prepare, path, chat, team, ticket, **params)
    message = await bot.send_document(
        chat_id=chat,
        document=BufferedInputFile(result.data, filename=result.filename),
        disable_notification=True,
        request_timeout=90,
    )
    return message.message_id, params["after"] + result.continue_by if result.continue_by else None
