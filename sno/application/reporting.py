"""Report periods, permissions and the data shared by all three export formats."""

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum

from sno.application.access import Access, Role
from sno.presentation import MOSCOW


class Section(IntEnum):
    OVERVIEW = 0
    TICKETS = 1
    TEAM = 2
    SUBSCRIPTIONS = 3
    POSTS = 4
    USAGE = 5
    AUDIT = 6


SECTIONS = {
    Section.OVERVIEW: "Сводка",
    Section.TICKETS: "Обращения",
    Section.TEAM: "Команда",
    Section.SUBSCRIPTIONS: "Подписки",
    Section.POSTS: "Рассылки",
    Section.USAGE: "Использование",
    Section.AUDIT: "Аудит",
}
ORDINARY_SECTIONS = tuple(section for section in Section if Section.OVERVIEW < section < Section.AUDIT)


def section_bit(section: Section) -> int:
    return 1 << (section.value - 1)


ALL_SECTIONS = (1 << len(ORDINARY_SECTIONS)) - 1
AUDIT_SECTION = section_bit(Section.AUDIT)


@dataclass(frozen=True)
class Scope:
    """Five independent report sections or the separate security audit."""

    mask: int

    def __post_init__(self):
        if not (1 <= self.mask <= ALL_SECTIONS or self.mask == AUDIT_SECTION):
            raise ValueError("Invalid report scope")

    @classmethod
    def of(cls, section: Section):
        return cls(ALL_SECTIONS if section == Section.OVERVIEW else section_bit(section))

    @property
    def audit(self) -> bool:
        return self.mask == AUDIT_SECTION

    @property
    def sections(self) -> tuple[Section, ...]:
        if self.audit:
            return (Section.AUDIT,)
        return tuple(section for section in ORDINARY_SECTIONS if self.mask & section_bit(section))

    @property
    def title(self) -> str:
        if self.mask == ALL_SECTIONS:
            return "Все разделы"
        return ", ".join(SECTIONS[section] for section in self.sections)

    def require(self, access: Access):
        access.require(Role.AUDITOR if self.audit else Role.ANALYST)


def local_day(now: int) -> dt.date:
    return dt.datetime.fromtimestamp(now, MOSCOW).date()


class ReportLimit(ValueError):
    """The selected period is invalid or too large to export."""


@dataclass(frozen=True)
class Period:
    first: dt.date
    last: dt.date

    def validate(self, now: int):
        if not (self.first <= self.last <= local_day(now)) or (self.last - self.first).days >= 366:
            raise ReportLimit("Укажите период до 366 дней, заканчивающийся сегодня или раньше.")
        return self

    @classmethod
    def recent(cls, days: int, now: int):
        today = local_day(now)
        return cls(today - dt.timedelta(days=days - 1), today)

    @classmethod
    def decode(cls, code: int, now: int):
        if not code:
            return cls.recent(7, now)
        text = str(code)
        try:
            if len(text) != 16:
                raise ValueError
            period = cls(dt.date.fromisoformat(text[:8]), dt.date.fromisoformat(text[8:]))
        except ValueError:
            raise ReportLimit("Некорректный период. Выберите даты заново.") from None
        return period.validate(now)

    @classmethod
    def parse(cls, text: str, now: int):
        try:
            values = re.split(r"\s*[-–—]\s*|\s+", text.strip())
            first, last = (dt.datetime.strptime(value, "%d.%m.%Y").date() for value in values)
        except ValueError:
            raise ReportLimit("Проверьте даты и попробуйте ещё раз.") from None
        return cls(first, last).validate(now)

    @property
    def code(self) -> int:
        return int(self.first.strftime("%Y%m%d") + self.last.strftime("%Y%m%d"))

    @property
    def bounds(self) -> tuple[int, int]:
        def start(day: dt.date) -> int:
            return int(dt.datetime.combine(day, dt.time.min, MOSCOW).timestamp())

        return start(self.first), start(self.last + dt.timedelta(days=1))

    @property
    def label(self) -> str:
        return f"{self.first:%d.%m.%Y} — {self.last:%d.%m.%Y}"


Cell = str | int | float | None


@dataclass(frozen=True)
class Table:
    title: str
    columns: tuple[str, ...]
    rows: Sequence[tuple[Cell, ...]]
    note: str = ""


@dataclass(frozen=True)
class Report:
    scope: Scope
    period: Period
    generated: int
    tables: list[Table]
    metrics: dict[str, Cell]
    note: str
