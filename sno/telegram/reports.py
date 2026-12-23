"""Private report menu and durable export delivery."""

import asyncio
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile

from sno.application.access import Access, Role
from sno.application.reporting import SECTIONS, Period, ReportLimit, Section
from sno.domain import AccessDenied, Unavailable
from sno.export.report import Format, document
from sno.sqlite.reports import load_report
from sno.sqlite.roles import Directory
from sno.telegram.context import HOME, Context

ACTIONS = {"stats", "report", "reportdate", "reportfile", "reportquick"}
FORMATS = {Format.HTML: "HTML", Format.XLSX: "Excel", Format.CSV: "CSV"}


def panel(ctx: Context, section: Section, period: Period, *, message=""):
    section.require(ctx.access)
    ctx.state_to()
    choices = [item for item in Section if item != Section.AUDIT or ctx.access.allows(Role.AUDITOR)]
    rows = [
        [
            (
                "✓ " + SECTIONS[item] if item == section else SECTIONS[item],
                f"report:{item.value}:{period.code}",
            )
            for item in choices[i : i + 2]
        ]
        for i in range(0, len(choices), 2)
    ]
    audience = ""
    if section == Section.SUBSCRIPTIONS:
        counts = sorted(ctx.people.audience(), key=lambda row: -row[1])
        audience = "\n\nПодписчики по темам сейчас\n" + "\n".join(
            f"{title} — {count}" for title, count in counts[:8]
        )
    ctx.say(
        f"📊 Статистика СНО\n{SECTIONS[section]} · {period.label} МСК\n\n"
        "Подписчики по темам и очередь обращений отражают состояние на момент формирования. "
        "CSV по нескольким таблицам придёт в архиве." + audience + (f"\n\n{message}" if message else ""),
        *rows,
        [
            ("7 дней", f"reportquick:{section.value}:7"),
            ("30 дней", f"reportquick:{section.value}:30"),
            ("Свой период", f"reportdate:{section.value}:{period.code}"),
        ],
        [
            (name, f"reportfile:{section.value * 10 + kind.value}:{period.code}")
            for kind, name in FORMATS.items()
        ],
        [("‹ Редакция", "admin")],
    )


def action(ctx: Context, name: str, number: int, code: int):
    value, option = divmod(number, 10) if name == "reportfile" else (number, 0)
    try:
        section = Section(value)
        kind = Format(option) if name == "reportfile" else None
    except ValueError:
        raise Unavailable from None
    section.require(ctx.access)
    if name == "reportquick":
        if code not in (7, 30):
            raise Unavailable
        return panel(ctx, section, Period.recent(code, ctx.now))
    try:
        period = Period.decode(code, ctx.now)
    except ReportLimit as exc:
        return ctx.notice(str(exc))
    if name == "reportdate":
        ctx.state_to(f"reportdate:{section.value}:{period.code}")
        return ctx.say(
            "Введите начало и конец периода двумя датами через пробел.\n"
            f"Например, {period.first:%d.%m.%Y} {period.last:%d.%m.%Y}",
            [("‹ К отчётам", f"report:{section.value}:{period.code}")],
        )
    if kind:
        if not ctx.outbox.report(
            ctx.chat, {"section": section.value, "period": period.code, "format": kind.value}
        ):
            return ctx.notice("Предыдущий отчёт ещё готовится.")
        ctx.audit(
            "report_request",
            outcome="requested",
            detail=f"{SECTIONS[section]} · {FORMATS[kind]} · {period.label}",
        )
        return ctx.notice("Готовлю отчёт. Файл придёт в этот чат.")
    return panel(ctx, section, period)


def dates(ctx: Context, section: int, code: int, text: str):
    chosen = Section(section)
    chosen.require(ctx.access)
    try:
        period = Period.parse(text, ctx.now)
    except ReportLimit as exc:
        return ctx.say(str(exc), [("‹ К отчётам", f"report:{section}:{code}")], HOME)
    return panel(ctx, chosen, period)


def prepare(path: str, section: Section, period: Period, now: int, access: Access, kind: Format):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute("BEGIN")
        report = load_report(db, section, period, now, access)
    return document(report, kind)


async def send_report(directory: Directory, bot: Bot, chat: int, params: dict) -> int:
    if chat <= 0:
        raise AccessDenied
    section = Section(params["section"])
    kind = Format(params["format"])
    access = Access(directory.member(chat).roles)
    section.require(access)
    now = int(time.time())
    period = Period.decode(params["period"], now)
    path = directory.db.execute("PRAGMA database_list").fetchone()["file"]
    result = await asyncio.to_thread(prepare, path, section, period, now, access, kind)
    current = Access(directory.member(chat).roles)
    section.require(current)
    if access.allows(Role.AUDITOR) and not current.allows(Role.AUDITOR):
        raise AccessDenied
    msg = await bot.send_document(
        chat_id=chat,
        document=BufferedInputFile(result.data, filename=result.filename),
        disable_notification=True,
        protect_content=True,
        request_timeout=90,
    )
    return msg.message_id
