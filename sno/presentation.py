"""Display conventions shared by Telegram and offline transcripts."""

import datetime as dt

from sno.domain import Entry

MOSCOW = dt.timezone(dt.timedelta(hours=3))


def stamp(timestamp):
    return dt.datetime.fromtimestamp(timestamp, MOSCOW).strftime("%d.%m.%Y %H:%M")


def short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def filename(item: Entry, limit=58) -> str:
    name = " ".join((item.payload.get("name") or "").split())
    if not name:
        labels = {
            "live_photo": "Живое фото",
            "photo": "Фото",
            "animation": "GIF",
            "video": "Видео",
            "audio": "Аудио",
            "voice": "Голосовое сообщение",
        }
        return next((title for kind, title in labels.items() if kind in item.payload), "Документ")
    if len(name) <= limit:
        return name
    return name[: limit - 10] + "…" + name[-9:]


def file_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024**2:
        return f"{size / 1024:.1f} КБ"
    return f"{size / 1024**2:.1f} МБ"


def file_label(item: Entry) -> str:
    name = filename(item)
    return f"{name} · {file_size(item.size)}" if item.size else name


def summary(item: Entry) -> str:
    if "text" in item.payload:
        return " ".join(item.payload["text"].split())
    caption = " ".join(item.payload.get("caption", "").split())
    return "📎 " + file_label(item) + (" — " + caption if caption else "")
