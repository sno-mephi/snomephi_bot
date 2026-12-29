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

from sno.application.access import Access, Role
from sno.application.reporting import ReportLimit
from sno.domain import AccessDenied, Unavailable
from sno.legacy.store import migrated
from sno.sqlite.audit import record
from sno.sqlite.database import setting, transaction
from sno.sqlite.outbox import Outbox
from sno.sqlite.publications import Publications
from sno.sqlite.roles import Directory
from sno.sqlite.tickets import Tickets
from sno.telegram.api import METHODS, NETWORK_ERRORS
from sno.telegram.contacts import contact_case
from sno.telegram.context import publish_due, queue
from sno.telegram.exports import send_export
from sno.telegram.history import for_delivery
from sno.telegram.limits import TelegramLimitError, Traffic
from sno.telegram.reports import send_report
from sno.telegram.screens import show

logger = logging.getLogger(__name__)


def now():
    return int(time.time())


def rejected(db, job, team, error, *, history=None):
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
        if not again and job["method"] == "report":
            record(db, now(), job["chat"], "report_delivery", outcome="failed", detail=str(code))
            if code != 403:
                hint = str(error) if isinstance(error, ReportLimit) else "Попробуйте ещё раз через /stats."
                queue(outbox, job["chat"], f"Не удалось выдать отчёт. {hint}")
        elif not again and history is not None:
            if code != 403:
                queue(outbox, job["chat"], f"Не удалось показать историю №{history}. Попробуйте ещё раз.")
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


async def record_delivery(save, *args):
    """After Telegram accepted the message, retry the local write without resending it."""
    delay = 0.1
    while True:
        try:
            save(*args)
            return
        except sqlite3.OperationalError as exc:
            logger.error("Cannot persist delivery: %s", getattr(exc, "sqlite_errorname", "OperationalError"))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)


def complete_report(outbox: Outbox, job, message: int):
    with transaction(outbox.db):
        outbox.complete(job["id"], message)
        record(outbox.db, now(), job["chat"], "report_delivery")


async def deliver(db, bot: Bot, job, team, *, owner: int = 0):
    chat = job["chat"]
    outbox = Outbox(db)
    if job["post"] and not outbox.subscribed(job["post"], chat):
        outbox.skip(job["id"])
        return
    method = job["method"]
    if method in ("history", "attachment"):
        # A previous build may have left group history in the delivery queue.
        outbox.skip(job["id"])
        return
    history = None
    try:
        params = json.loads(job["payload"])
        if method == "screen":
            if params.get("moderator_only"):
                Access(Directory(db, owner).member(chat).roles).require(Role.MODERATOR)
            history = params.get("history")
            if history is not None:
                for_delivery(Directory(db, owner), chat, history)
            if (number := params.get("profile")) is not None:
                if chat <= 0:
                    raise Unavailable
                access = Access(Directory(db, owner).member(chat).roles)
                contact_case(Tickets(db), access, number)
            message_id = await show(bot, outbox, chat, params)
        elif method == "export":
            history = job["ticket"]
            try:
                message_id, resume = await send_export(Directory(db, owner), bot, chat, history, params)
            except ValueError as exc:
                rejected(db, job, team, exc, history=history)
                return
            if resume is not None:
                await record_delivery(outbox.continue_export, job["id"], params, resume)
                return
        elif method == "report":
            message_id = await send_report(Directory(db, owner), bot, chat, params)
        else:
            result = await bot(METHODS[method](chat_id=chat, **params))
            message_id = params.get("message_id") if isinstance(result, bool) else result.message_id
    except (AccessDenied, Unavailable):
        with transaction(db):
            outbox.skip(job["id"])
            if method == "report":
                record(db, now(), chat, "report_delivery", outcome="denied")
        return
    except ReportLimit as exc:
        rejected(db, job, team, exc)
        return
    except NETWORK_ERRORS as exc:
        if isinstance(exc, TelegramBadRequest) and "message is not modified" in exc.message.lower():
            await record_delivery(outbox.complete, job["id"], params.get("message_id"))
            return
        rejected(db, job, team, exc, history=history)
        return
    except sqlite3.Error:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed jobs must not stall unrelated deliveries
        logger.error("Delivery %s invalid: %s", job["id"], type(exc).__name__)
        if method == "report":
            rejected(db, job, team, exc)
        else:
            outbox.reject(job, "failed", now(), type(exc).__name__)
        return
    if method == "report":
        await record_delivery(complete_report, outbox, job, message_id)
        return
    await record_delivery(outbox.complete, job["id"], message_id)


async def scheduler(db, stop: asyncio.Event, *, gate: asyncio.Event | None = None):
    publications = Publications(db)
    outbox = Outbox(db)
    retry_at = {}
    while not stop.is_set():
        if migrated(db) or setting(db, "bridge_return") == "1":
            for number in publications.due_numbers(now()):
                if gate and not gate.is_set():
                    break
                if retry_at.get(number, 0) > now():
                    continue
                try:
                    with transaction(db):
                        publish_due(publications, outbox, now(), scheduled_id=number)
                except TelegramLimitError as exc:
                    with transaction(db):
                        publications.schedule(number, None)
                        queue(
                            outbox,
                            publications.get(number).author,
                            f"Пост №{number} возвращён в черновики. {exc}",
                        )
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    IndexError,
                    StopIteration,
                    Unavailable,
                    sqlite3.IntegrityError,
                ) as exc:
                    logger.error("Cannot schedule post %s: %s", number, type(exc).__name__)
                    retry_at[number] = now() + 300
                else:
                    retry_at.pop(number, None)
                await asyncio.sleep(0)
        await asyncio.sleep(1)


async def sender(db, bot: Bot, team: int, traffic: Traffic, stop: asyncio.Event, *, owner: int = 0):
    outbox = Outbox(db)
    while not stop.is_set():
        try:
            if traffic.until > time.time():
                await asyncio.sleep(0.5)
                continue
            jobs = outbox.ready(now())
            job = next((j for j in jobs if traffic.ready(j["chat"])), None)
            if job is None:
                await asyncio.sleep(0.1)
                continue
            await deliver(db, bot, job, team, owner=owner)
            await asyncio.sleep(0)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.error("sender: %s", type(exc).__name__)
            await asyncio.sleep(3)
