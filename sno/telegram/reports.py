"""Private report menu and durable export delivery."""

import asyncio
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile
from aiogram.utils.formatting import Bold, Code

from sno.application.access import Access, Role
from sno.application.reporting import SECTIONS, Period, ReportLimit, Section
from sno.domain import AccessDenied, Unavailable
from sno.export.report import Format, document
from sno.sqlite.reports import load_report
from sno.sqlite.roles import Directory
from sno.telegram.context import Context
from sno.telegram.formatting import formatted

ACTIONS = {"stats", "report", "reportsections", "reportdate", "reportfile", "reportquick"}
FORMATS = {Format.HTML: "HTML", Format.XLSX: "Excel", Format.CSV: "CSV"}
PRESETS = {7: ("7 дней", "Последние 7 дней"), 30: ("30 дней", "Последние 30 дней")}


def checked(label: str, selected: bool) -> str:
    return f"✓ {label}" if selected else label


def panel(ctx: Context, section: Section, period: Period):
    ctx.state_to()
    preset = next((days for days in PRESETS if period == Period.recent(days, ctx.now)), None)
    title = SECTIONS[section]
    range_label = PRESETS[preset][1] if preset is not None else "Свой период"
    ctx.say(
        formatted(
            Bold("Статистика СНО"),
            "\nРаздел · ",
            Bold(title),
            f"\nПериод · {range_label}\n{period.label} (МСК)",
        ),
        [
            *(
                (checked(label, days == preset), f"reportquick:{section.value}:{days}")
                for days, (label, _) in PRESETS.items()
            ),
            (checked("Свой период", preset is None), f"reportdate:{section.value}:{period.code}"),
        ],
        [(f"Раздел · {title} ⌄", f"reportsections:{section.value}:{period.code}")],
        [
            (name, f"reportfile:{section.value * 10 + kind.value}:{period.code}")
            for kind, name in FORMATS.items()
        ],
        [("‹ Назад", "admin")],
    )


def sections(ctx: Context, section: Section, period: Period):
    ctx.state_to()
    buttons = [
        (checked(title, item == section), f"report:{item.value}:{period.code}")
        for item, title in SECTIONS.items()
        if item != Section.AUDIT or ctx.access.allows(Role.AUDITOR)
    ]
    buttons.append(("‹ Назад", f"report:{section.value}:{period.code}"))
    ctx.say(
        formatted(Bold("Статистика СНО · Раздел"), "\nВыберите раздел для выгрузки."),
        *(buttons[i : i + 2] for i in range(0, len(buttons), 2)),
    )


def date_prompt(ctx: Context, section: Section, code: int, error=""):
    ctx.say(
        formatted(
            Bold("Статистика СНО · Свой период"),
            "\n",
            error + "\n" if error else "",
            "Отправьте диапазон дат по МСК.\n",
            Code("ДД.ММ.ГГГГ — ДД.ММ.ГГГГ"),
        ),
        [("Отмена", f"report:{section.value}:{code}")],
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
        if code not in PRESETS:
            raise Unavailable
        return panel(ctx, section, Period.recent(code, ctx.now))
    try:
        period = Period.decode(code, ctx.now)
    except ReportLimit as exc:
        return ctx.notice(str(exc))
    if name == "reportsections":
        return sections(ctx, section, period)
    if name == "reportdate":
        ctx.state_to(f"reportdate:{section.value}:{period.code}")
        return date_prompt(ctx, section, period.code)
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
        if kind == Format.CSV and section not in (Section.POSTS, Section.AUDIT):
            return ctx.notice("Готовлю CSV. Таблицы придут одним ZIP-архивом.")
        return ctx.notice("Готовлю отчёт. Файл придёт в этот чат.")
    return panel(ctx, section, period)


def dates(ctx: Context, section: int, code: int, text: str):
    chosen = Section(section)
    chosen.require(ctx.access)
    try:
        period = Period.parse(text, ctx.now)
    except ReportLimit as exc:
        return date_prompt(ctx, chosen, code, error=str(exc))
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
