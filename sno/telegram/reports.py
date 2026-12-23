"""Private report menu and durable export delivery."""

import asyncio
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile
from aiogram.utils.formatting import Bold, Code

from sno.application.access import Access, Role
from sno.application.reporting import (
    ALL_SECTIONS,
    ORDINARY_SECTIONS,
    SECTIONS,
    Period,
    ReportLimit,
    Scope,
    Section,
    section_bit,
)
from sno.domain import AccessDenied, Unavailable
from sno.export.report import Format, document
from sno.sqlite.reports import load_report
from sno.sqlite.roles import Directory
from sno.telegram.context import Context
from sno.telegram.formatting import formatted

PICKER_ACTIONS = {"reporttoggle", "reportset", "reportdone", "reportcancel", "reportaudit"}
ACTIONS = {"stats", "report", "reportsections", "reportdate", "reportfile", "reportquick"} | PICKER_ACTIONS
FORMATS = {Format.HTML: "HTML", Format.XLSX: "Excel", Format.CSV: "CSV"}
PRESETS = {7: ("7 дней", "Последние 7 дней"), 30: ("30 дней", "Последние 30 дней")}
SCOPE_CODE = 100
AUDIT_CODE = 200
DEFAULT_SCOPE = Scope(ALL_SECTIONS)
AUDIT_SCOPE = Scope.of(Section.AUDIT)
BITS = {section_bit(item) for item in ORDINARY_SECTIONS}


@dataclass(frozen=True)
class View:
    scope: Scope
    back: Scope = DEFAULT_SCOPE

    @property
    def code(self) -> int:
        return AUDIT_CODE + self.back.mask if self.scope.audit else SCOPE_CODE + self.scope.mask

    @classmethod
    def decode(cls, value: int):
        # The previous release used one Section ID as the first callback field.
        if value >= AUDIT_CODE:
            back = Scope(value - AUDIT_CODE)
            if back.audit:
                raise Unavailable
            return cls(AUDIT_SCOPE, back)
        if value >= SCOPE_CODE:
            return cls(Scope(value - SCOPE_CODE))
        return cls(Scope.of(Section(value)))


@dataclass(frozen=True)
class Picker:
    nonce: int
    original: int
    selected: int
    period: Period

    @classmethod
    def active(cls, ctx: Context):
        ctx.access.require(Role.ANALYST)
        state, _, values = ctx.state.partition(":")
        if state != "reportpick":
            raise Unavailable
        nonce, original, selected, code = map(int, values.split(":"))
        return cls(nonce, original, selected, Period.decode(code, ctx.now))

    def show(self, ctx: Context):
        ctx.state_to(f"reportpick:{self.nonce}:{self.original}:{self.selected}:{self.period.code}")
        buttons = [
            (
                checked(SECTIONS[item], bool(self.selected & section_bit(item))),
                f"reporttoggle:{self.nonce}:{section_bit(item)}",
            )
            for item in ORDINARY_SECTIONS
        ]
        all_checked = self.selected == ALL_SECTIONS
        buttons.append(
            (
                "Снять все" if all_checked else "Все разделы",
                f"reportset:{self.nonce}:{0 if all_checked else ALL_SECTIONS}",
            )
        )
        count = self.selected.bit_count()
        done = [(f"Готово ({count})", f"reportdone:{self.nonce}", "primary")] if count else []
        can_audit = ctx.access.allows(Role.AUDITOR)
        ctx.say(
            formatted(
                Bold("Статистика СНО · Разделы"),
                "\nОтметьте нужные разделы. Можно несколько.\nВыбрано · ",
                Bold(f"{count} из {len(ORDINARY_SECTIONS)}"),
                "\nАудит выгружается отдельно." if can_audit else "",
            ),
            *(buttons[i : i + 2] for i in range(0, len(buttons), 2)),
            [
                *done,
                ("Отмена", f"reportcancel:{self.nonce}"),
            ],
            [("Аудит · отдельно", f"reportaudit:{self.nonce}")] if can_audit else [],
        )


def checked(label: str, selected: bool) -> str:
    return f"✓ {label}" if selected else label


def panel(ctx: Context, view: View, period: Period):
    view.scope.require(ctx.access)
    ctx.state_to()
    preset = next((days for days in PRESETS if period == Period.recent(days, ctx.now)), None)
    range_label = PRESETS[preset][1] if preset is not None else "Свой период"
    title = view.scope.title
    audit = view.scope.audit
    count = len(view.scope.sections)
    picker_label = title if count in (1, len(ORDINARY_SECTIONS)) else str(count)
    ctx.say(
        formatted(
            Bold("Статистика СНО · Аудит" if audit else "Статистика СНО"),
            "\n" if audit else f"\nРазделы ({count}) · ",
            "" if audit else Bold(title),
            ("" if audit else "\n") + f"Период · {range_label}\n{period.label} (МСК)",
        ),
        [
            *(
                (checked(label, days == preset), f"reportquick:{view.code}:{days}")
                for days, (label, _) in PRESETS.items()
            ),
            (checked("Свой период", preset is None), f"reportdate:{view.code}:{period.code}"),
        ],
        [(f"Разделы · {picker_label} ⌄", f"reportsections:{view.code}:{period.code}")] if not audit else [],
        [(name, f"reportfile:{view.code * 10 + kind.value}:{period.code}") for kind, name in FORMATS.items()],
        [("‹ К статистике", f"report:{View(view.back).code}:{period.code}")]
        if audit
        else [("‹ Назад", "admin")],
    )


def pick(ctx: Context, name: str, nonce: int, value: int):
    picker = Picker.active(ctx)
    if nonce != picker.nonce:
        raise Unavailable
    if name == "reportcancel":
        return panel(ctx, View(Scope(picker.original)), picker.period)
    if name == "reportaudit":
        return panel(ctx, View(AUDIT_SCOPE, Scope(picker.original)), picker.period)
    if name == "reportdone":
        if not picker.selected:
            return ctx.notice("Отметьте хотя бы один раздел.")
        return panel(ctx, View(Scope(picker.selected)), picker.period)
    if name == "reporttoggle" and value in BITS:
        return replace(picker, selected=picker.selected ^ value).show(ctx)
    if name == "reportset" and value in (0, ALL_SECTIONS):
        return replace(picker, selected=value).show(ctx)
    raise Unavailable


def picker_text(ctx: Context, *, cancel=False):
    picker = Picker.active(ctx)
    if cancel:
        return panel(ctx, View(Scope(picker.original)), picker.period)
    return picker.show(ctx)


def date_prompt(ctx: Context, view: View, code: int, error=""):
    ctx.say(
        formatted(
            Bold("Статистика СНО · Свой период"),
            "\n",
            error + "\n" if error else "",
            "Отправьте диапазон дат по МСК.\n",
            Code("ДД.ММ.ГГГГ — ДД.ММ.ГГГГ"),
        ),
        [("Отмена", f"report:{view.code}:{code}")],
    )


def action(ctx: Context, name: str, number: int, code: int):
    if name in PICKER_ACTIONS:
        return pick(ctx, name, number, code)
    value, option = divmod(number, 10) if name == "reportfile" else (number, 0)
    try:
        view = View.decode(value)
        kind = Format(option) if name == "reportfile" else None
    except ValueError:
        raise Unavailable from None
    view.scope.require(ctx.access)
    if name == "reportquick":
        if code not in PRESETS:
            raise Unavailable
        return panel(ctx, view, Period.recent(code, ctx.now))
    try:
        period = Period.decode(code, ctx.now)
    except ReportLimit as exc:
        return ctx.notice(str(exc))
    if name == "reportsections":
        scope = view.back if view.scope.audit else view.scope
        return Picker(ctx.update_id, scope.mask, scope.mask, period).show(ctx)
    if name == "reportdate":
        ctx.state_to(f"reportdate:{view.code}:{period.code}")
        return date_prompt(ctx, view, period.code)
    if kind:
        if not ctx.outbox.report(
            ctx.chat, {"scope": view.scope.mask, "period": period.code, "format": kind.value}
        ):
            return ctx.notice("Предыдущий отчёт ещё готовится.")
        ctx.audit(
            "report_request",
            outcome="requested",
            detail=f"{view.scope.title} · {FORMATS[kind]} · {period.label}",
        )
        if kind == Format.CSV and view.scope.sections not in ((Section.POSTS,), (Section.AUDIT,)):
            return ctx.notice("Готовлю CSV. Таблицы придут одним ZIP-архивом.")
        return ctx.notice("Готовлю отчёт. Файл придёт в этот чат.")
    return panel(ctx, view, period)


def dates(ctx: Context, value: int, code: int, text: str):
    view = View.decode(value)
    view.scope.require(ctx.access)
    try:
        period = Period.parse(text, ctx.now)
    except ReportLimit as exc:
        return date_prompt(ctx, view, code, error=str(exc))
    return panel(ctx, view, period)


def prepare(path: str, scope: Scope, period: Period, now: int, access: Access, kind: Format):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute("BEGIN")
        report = load_report(db, scope, period, now, access)
    return document(report, kind)


async def send_report(directory: Directory, bot: Bot, chat: int, params: dict) -> int:
    if chat <= 0:
        raise AccessDenied
    scope = Scope(params["scope"]) if "scope" in params else Scope.of(Section(params["section"]))
    kind = Format(params["format"])
    access = Access(directory.member(chat).roles)
    scope.require(access)
    now = int(time.time())
    period = Period.decode(params["period"], now)
    path = directory.db.execute("PRAGMA database_list").fetchone()["file"]
    result = await asyncio.to_thread(prepare, path, scope, period, now, access, kind)
    current = Access(directory.member(chat).roles)
    scope.require(current)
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
