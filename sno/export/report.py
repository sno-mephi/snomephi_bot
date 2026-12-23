"""Generate self-contained reports and spreadsheet-safe text exports."""

import csv
import datetime as dt
import io
from dataclasses import dataclass
from enum import IntEnum
from html import escape
from pathlib import Path
from string import Template
from zipfile import ZIP_DEFLATED, ZipFile

from xlsxwriter import Workbook

from sno.application.reporting import ALL_SECTIONS, Cell, Report, ReportLimit, Section, Table
from sno.presentation import stamp

PAGE = Template(Path(__file__).with_suffix(".html").read_text(encoding="utf-8"))
MAX_FILE_BYTES = 30 * 1024**2
STEMS = ("summary", "tickets", "team", "subscriptions", "posts", "usage", "audit")


class Format(IntEnum):
    HTML = 1
    XLSX = 2
    CSV = 3


@dataclass(frozen=True)
class Document:
    data: bytes
    filename: str


def visible(cell: Cell) -> str:
    return escape(str(cell)) if cell is not None else "—"


def chart(table: Table) -> str:
    values = [int(str(row[1])) for row in table.rows]
    if not values:
        return ""
    ceiling = max(4, ((max(values) + 3) // 4) * 4)
    points = [
        (50 + 840 * i / max(1, len(values) - 1), 168 - 144 * val / ceiling) for i, val in enumerate(values)
    ]
    lines = "".join(f'<line x1="36" y1="{y}" x2="900" y2="{y}"/>' for y in range(24, 169, 36))
    labels = "".join(f'<text x="28" y="{28 + i * 36}">{ceiling - i * ceiling // 4}</text>' for i in range(5))
    coords = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
    dates = "".join(
        f'<text x="{points[i][0]:.2f}" y="188">{visible(table.rows[i][0])[-5:]}</text>'
        for i in sorted({i * (len(points) - 1) // 5 for i in range(6)})
    )
    peak = values.index(max(values))
    x, y = points[peak]
    return (
        '<div class="chart-card"><svg class="chart-svg" viewBox="0 0 920 200" role="img" '
        'aria-label="Динамика новых обращений по дням">'
        f'<g stroke="#bbbbbb" stroke-width=".75" stroke-dasharray="2 3">{lines}</g>'
        f'<g fill="#666666" font-size="10" text-anchor="end">{labels}</g>'
        f'<polyline fill="none" stroke="#506962" stroke-width="2" stroke-linejoin="round" points="{coords}"/>'
        f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4" fill="#c8a96e"/>'
        f'<g fill="#666666" font-size="10" text-anchor="middle">{dates}</g></svg></div>'
    )


def section_html(table: Table, num: int) -> str:
    columns = "".join(f'<th scope="col">{visible(col)}</th>' for col in table.columns)
    rows = (
        "".join("<tr>" + "".join(f"<td>{visible(cell)}</td>" for cell in row) + "</tr>" for row in table.rows)
        or f'<tr><td colspan="{len(table.columns)}">Нет данных за выбранный период</td></tr>'
    )
    note = f'<p class="section-desc">{escape(table.note)}</p>' if table.note else ""
    plot = chart(table) if table.title == "Обращения по дням" else ""
    return (
        f'<section class="report-section" id="table-{num}">'
        f'<div class="section-head"><h2 class="section-title">{escape(table.title)}</h2></div>{note}{plot}'
        f'<div class="table-wrap"><table class="data-table"><thead><tr>{columns}</tr></thead>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def html(report: Report) -> bytes:
    cards = []
    captions = {
        "Обращения": "Новые обращения за период",
        "Ждут ответа": "На момент формирования",
        "До первого ответа": "Медиана для обращений периода",
        "Принято Telegram": "Отправки по рассылкам периода",
    }
    for i, (title, value) in enumerate(report.metrics.items()):
        accent = (" kpi-card--teal", " kpi-card--warm")[i] if i < 2 else ""
        cards.append(
            f'<div class="kpi-card{accent}"><div class="kpi-overline">{escape(title)}</div>'
            f'<div class="kpi-value">{visible(value)}</div><div class="kpi-caption">{captions[title]}</div></div>'
        )
    metrics = (
        '<section class="kpi-grid" aria-label="Ключевые показатели">' + "".join(cards) + "</section>"
        if cards
        else ""
    )
    return PAGE.substitute(
        title="Журнал безопасности" if report.scope.audit else "Статистика бота",
        section=escape(report.scope.title),
        period=report.period.label,
        generated=stamp(report.generated),
        note=escape(report.note),
        metrics=metrics,
        navigation="".join(
            f'<a class="nav-link" href="#table-{i}">{escape(table.title)}</a>'
            for i, table in enumerate(report.tables, 1)
        ),
        tables="".join(section_html(table, i) for i, table in enumerate(report.tables, 1)),
    ).encode()


def csv_cell(cell: Cell) -> Cell:
    if isinstance(cell, str) and cell.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + cell
    return cell


def csv_table(table: Table) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(table.columns)
    writer.writerows(tuple(csv_cell(cell) for cell in row) for row in table.rows)
    return buffer.getvalue().encode("utf-8-sig")


def metadata(report: Report) -> Table:
    return Table(
        "Об отчёте",
        ("Поле", "Значение"),
        [
            ("Разделы", report.scope.title),
            ("Период, МСК", report.period.label),
            ("Сформирован, МСК", stamp(report.generated)),
            ("О данных", report.note),
            *report.metrics.items(),
            *((table.title, table.note) for table in report.tables if table.note),
        ],
    )


def write_cell(sheet, row: int, column: int, label: str, cell: Cell, day_format, time_format):
    if cell is None:
        return
    if isinstance(cell, str):
        if label == "Дата, МСК":
            sheet.write_datetime(row, column, dt.date.fromisoformat(cell), day_format)
        elif label.endswith(", МСК") and len(cell) == 16:
            sheet.write_datetime(row, column, dt.datetime.strptime(cell, "%d.%m.%Y %H:%M"), time_format)
        else:
            sheet.write_string(row, column, cell)
    else:
        sheet.write_number(row, column, cell)


def xlsx(report: Report) -> bytes:
    buffer = io.BytesIO()
    with Workbook(
        buffer, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    ) as book:
        header = book.add_format(
            {"bold": True, "bg_color": "#506962", "font_color": "#ffffff", "text_wrap": True}
        )
        day_format = book.add_format({"num_format": "dd.mm.yyyy"})
        time_format = book.add_format({"num_format": "dd.mm.yyyy hh:mm"})
        for table in (metadata(report), *report.tables):
            sheet = book.add_worksheet(table.title[:31])
            sheet.freeze_panes(1, 0)
            sheet.set_row(0, 30)
            for column, label in enumerate(table.columns):
                sheet.set_column(column, column, min(52, max(19, len(label) + 4)))
                sheet.write_string(0, column, label, header)
            for row, cells in enumerate(table.rows, 1):
                for column, cell in enumerate(cells):
                    write_cell(sheet, row, column, table.columns[column], cell, day_format, time_format)
            sheet.autofilter(0, 0, len(table.rows), len(table.columns) - 1)
        if Section.TICKETS in report.scope.sections:
            daily = next(table for table in report.tables if table.title == "Обращения по дням")
            plot = book.add_chart({"type": "line"})
            plot.add_series(
                {
                    "name": "Обращения",
                    "categories": [daily.title, 1, 0, len(daily.rows), 0],
                    "values": [daily.title, 1, 1, len(daily.rows), 1],
                }
            )
            plot.set_x_axis({"date_axis": True, "num_format": "dd.mm"})
            book.get_worksheet_by_name(daily.title).insert_chart(2, len(daily.columns) + 1, plot)
    return buffer.getvalue()


def document(report: Report, format: Format) -> Document:
    stem = (
        STEMS[Section.OVERVIEW]
        if report.scope.mask == ALL_SECTIONS
        else "-".join(STEMS[section] for section in report.scope.sections)
    )
    name = f"sno-{stem}-{report.period.first}-{report.period.last}"
    if format == Format.HTML:
        data, extension = html(report), "html"
    elif format == Format.XLSX:
        data, extension = xlsx(report), "xlsx"
    elif len(report.tables) == 1:
        data, extension = csv_table(report.tables[0]), "csv"
    else:
        buffer = io.BytesIO()
        with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
            for i, table in enumerate((metadata(report), *report.tables)):
                archive.writestr(f"{i:02d}-{table.title}.csv", csv_table(table))
        data, extension = buffer.getvalue(), "zip"
    if len(data) > MAX_FILE_BYTES:
        raise ReportLimit("Файл слишком большой. Выберите более короткий период или раздел.")
    return Document(data, f"{name}.{extension}")
