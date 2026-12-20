"""Render bounded, self-contained HTML parts. Never serialize raw Telegram objects."""

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from html import escape
from pathlib import Path
from string import Template

from sno.domain import Entry, Ticket
from sno.presentation import MOSCOW, file_size, filename, short, stamp, summary

# Leave space for the document wrapper and keep peak memory below the container limit.
PART_BYTES = 8 * 1024**2
TEAM = "СНО НИЯУ МИФИ"


def templates() -> dict[str, Template]:
    source = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    page, *parts = re.split(r"<!-- template (\w+) -->", source)
    return {"page": Template(page), **{k: Template(v.strip()) for k, v in zip(parts[::2], parts[1::2])}}


TEMPLATES = templates()


@dataclass(frozen=True)
class Document:
    data: bytes
    filename: str
    continue_by: int | None


def attachment(item: Entry) -> str:
    name = item.payload.get("name") or filename(item)
    extension = name.rpartition(".")[2].upper() if "." in name else ""
    kind = extension if re.fullmatch(r"[A-Z0-9]{1,4}", extension) else "FILE"
    badge = {"PDF": "pdf", "DOCX": "docx", "PPTX": "pptx"}.get(kind, "img")
    meta = f"{kind} · {file_size(item.size)}" if item.size else "Вложение"
    return TEMPLATES["attachment"].substitute(name=escape(name), meta=meta, kind=kind, badge=badge)


def message_body(item: Entry) -> str:
    data = item.payload
    text = data.get("text") or data.get("caption", "")
    if item.size is None and not text:
        # Only known display fields are safe, especially for copyMessage snapshots.
        text = data.get("name") or filename(item)
        details = data.get("snapshot", data)
        for option in details.get("options", []) or details.get("tasks", []):
            text += "\n• " + option.get("text", "")
        for key in ("description", "explanation"):
            if details.get(key):
                text += "\n" + details[key]
    body = f"<p>{escape(text)}</p>" if text else ""
    return body + (attachment(item) if item.size is not None else "")


def document(ticket: Ticket, entries: Iterable[Entry], part: int) -> Document:
    student = escape(ticket.alias or "Без имени")
    index, articles = bytearray(), bytearray()
    count = files = first = last = 0
    day = ""
    resume = None
    for item in entries:
        author = TEAM if item.side == "team" else student
        when = dt.datetime.fromtimestamp(item.created, MOSCOW)
        date = when.strftime("%d.%m.%Y")
        row = (
            TEMPLATES["index"]
            .substitute(
                n=count + 1,
                author=author,
                excerpt=escape(short(summary(item), 86)),
                time=when.strftime("%d.%m · %H:%M"),
            )
            .encode()
        )
        divider = f'<div class="date-divider">{date}</div>' if day != date else ""
        article = (
            divider
            + TEMPLATES["article"].substitute(
                n=count + 1,
                author=author,
                avatar=TEMPLATES[item.side].template,
                time=when.strftime("%H:%M"),
                side="sno" if item.side == "team" else "user",
                body=message_body(item),
            )
        ).encode()
        if count and len(index) + len(articles) + len(row) + len(article) > PART_BYTES:
            resume = count
            break
        if not count:
            first = item.created
        last, day = item.created, date
        index.extend(row)
        articles.extend(article)
        count += 1
        files += item.size is not None

    if not count:
        raise ValueError("Empty history")
    multiple = part > 1 or resume is not None
    page = TEMPLATES["page"].substitute(
        number=ticket.id,
        topic=escape(ticket.topic),
        student=student,
        count=count,
        files=files,
        period=f"{stamp(first)} — {stamp(last)} МСК",
        generated=dt.datetime.now(MOSCOW).strftime("%d.%m.%Y, %H:%M"),
        part=f" · часть {part}" if multiple else "",
        index=index.decode(),
        articles=articles.decode(),
    )
    suffix = f"-{part:03}" if multiple else ""
    return Document(page.encode(), f"sno-{ticket.id}{suffix}.html", resume)
