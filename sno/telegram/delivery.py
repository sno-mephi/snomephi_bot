import asyncio
import json
import logging
import sqlite3
import time

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiohttp import ClientError

from sno.domain import AccessDenied, Unavailable
from sno.legacy.store import migrated
from sno.sqlite.database import transaction
from sno.sqlite.outbox import Outbox
from sno.sqlite.publications import Publications
from sno.sqlite.tickets import Tickets
from sno.telegram.api import METHODS, NETWORK_ERRORS, render
from sno.telegram.context import publish_due, queue
from sno.telegram.exports import send_export
from sno.telegram.screens import show, show_history

logger = logging.getLogger(__name__)


def now():
    return int(time.time())


def rejected(db, job, team, error):
    retry = error.retry_after if isinstance(error, TelegramRetryAfter) else 0
    temporary = isinstance(error, (TelegramNetworkError, TelegramServerError, OSError, ClientError))
    again = retry or (temporary and job["attempts"] < 10)
    delay = max(retry, min(1800, 2 ** min(job["attempts"] + 1, 11)))
    status = "ready" if again else "failed"
    code = 403 if isinstance(error, TelegramForbiddenError) else type(error).__name__
    logger.warning("Delivery %s: %s status=%s", job["id"], code, status)
    outbox = Outbox(db)
    with transaction(db):
        outbox.reject(job, status, now() + delay, code)
        if not again and job["method"] in ("history", "attachment", "export"):
            if code != 403:
                queue(
                    outbox, job["chat"], f"Не удалось показать историю №{job['ticket']}. Попробуйте ещё раз."
                )
        elif not again and job["ticket"]:
            ticket = Tickets(db).get(job["ticket"])
            dest = ticket.person if job["chat"] == team else team
            if ticket.assigned and job["chat"] == ticket.assigned:
                dest = ticket.person
            elif ticket.assigned and job["chat"] == ticket.person and ticket.status == "working":
                dest = ticket.assigned
            queue(
                outbox, dest, f"№{ticket.id} · Telegram не принял сообщение. Для связи с СНО — sno@mephi.ru."
            )


async def deliver(db, bot: Bot, job, team):
    chat = job["chat"]
    outbox = Outbox(db)
    if job["post"] and not outbox.subscribed(job["post"], chat):
        outbox.skip(job["id"])
        return
    params = json.loads(job["payload"])
    try:
        if job["method"] == "screen":
            message_id = await show(bot, outbox, chat, params)
        elif job["method"] == "export":
            try:
                message_id, resume = await send_export(db, bot, chat, team, job["ticket"], params)
            except (AccessDenied, Unavailable):
                outbox.skip(job["id"])
                return
            except ValueError as exc:
                rejected(db, job, team, exc)
                return
            if resume is not None:
                outbox.continue_export(job["id"], params, resume)
                return
        elif job["method"] == "history":
            message_id = await show_history(bot, outbox, chat, job["ticket"], params)
        elif job["method"] == "attachment":
            method, body = render(params)
            result = await bot(METHODS[method](chat_id=chat, disable_notification=True, **body))
            message_id = result.message_id
        else:
            result = await bot(METHODS[job["method"]](chat_id=chat, **params))
            message_id = params.get("message_id") if isinstance(result, bool) else result.message_id
    except NETWORK_ERRORS as exc:
        if isinstance(exc, TelegramBadRequest) and "message is not modified" in exc.message.lower():
            outbox.complete(job["id"], params.get("message_id"))
            return
        rejected(db, job, team, exc)
        return
    outbox.complete(job["id"], message_id)


async def sender(db, bot: Bot, team: int, stop: asyncio.Event):
    publications = Publications(db)
    outbox = Outbox(db)
    next_send = {}
    last_check = 0
    while not stop.is_set():
        try:
            if now() > last_check:
                last_check = now()
                if migrated(db) and publications.pending(now()):
                    with transaction(db):
                        publish_due(publications, outbox, now())
            jobs = outbox.ready(now())
            job = next((j for j in jobs if next_send.get(j["chat"], 0) <= time.monotonic()), None)
            if job is None:
                await asyncio.sleep(0.1)
                continue
            await deliver(db, bot, job, team)
            spacing = 3.1 if job["chat"] < 0 else 0.95
            if job["method"] in ("screen", "history"):
                spacing = 0.35
            next_send[job["chat"]] = time.monotonic() + spacing
            await asyncio.sleep(0.05)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.error("sender: %s", type(exc).__name__)
            await asyncio.sleep(3)
