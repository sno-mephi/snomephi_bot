"""Convert Telegram messages to replayable payloads, keeping transport metadata separate."""

import io
import zipfile

from aiogram import Bot
from aiogram.types import Message, Poll

LIMIT = 20 * 1024 * 1024
CAPTIONABLE = {"photo", "live_photo", "animation", "document", "video", "audio", "voice"}
FILES = CAPTIONABLE | {"video_note", "sticker"}
COPY_TYPES = {
    "dice": "Бросок",
    "game": "Игра",
    "story": "История Telegram",
    "checklist": "Список задач",
    "rich_message": "Форматированное сообщение",
    "poll": "Опрос",
}


class TooLarge(Exception):
    pass


class DownloadBuffer(io.BytesIO):
    def write(self, data, /):
        if self.tell() + len(data) > LIMIT:
            raise TooLarge
        return super().write(data)


def attachment(message: Message):
    # Telegram also populates document for GIFs and photo for live photos.
    kind = message.content_type
    if kind == "photo" and message.photo:
        return message.photo[-1]
    return getattr(message, kind) if kind in FILES else None


def still_photo(message: Message):
    if message.live_photo:
        photos = message.live_photo.photo or message.photo
        if photos:
            return photos[-1]
    return None


def media_content(message: Message, item) -> dict:
    kind = str(message.content_type)
    result = {kind: item.file_id, "uid": item.file_unique_id, "name": getattr(item, "file_name", None) or ""}
    if kind == "video_note":
        result["name"] = f"Видеокружок · {item.duration} с"
    if kind == "sticker":
        result["name"] = f"Стикер {item.emoji or ''}".strip()
    if kind in CAPTIONABLE:
        result["caption"] = message.caption or ""
        result["caption_entities"] = [e.model_dump(exclude_none=True) for e in message.caption_entities or []]
    if kind in {"photo", "video", "animation", "live_photo"}:
        if message.has_media_spoiler:
            result["has_spoiler"] = True
        if message.show_caption_above_media:
            result["show_caption_above_media"] = True
    if kind == "live_photo":
        still = still_photo(message)
        if still:
            result["photo"] = still.file_id
            result["uid"] += ":" + still.file_unique_id
        else:
            result = copy_content(message, "Живое фото") | {"uid": item.file_unique_id}
    return result


def copy_content(message: Message, label: str) -> dict:
    original = getattr(message, message.content_type)
    return {
        "from_chat_id": message.chat.id,
        "message_id": message.message_id,
        "name": label,
        "snapshot": original.model_dump(mode="json", exclude_none=True),
    }


def poll_content(message: Message, poll: Poll) -> dict:
    label = "Опрос · " + poll.question
    correct = poll.correct_option_ids
    if correct is None and poll.correct_option_id is not None:
        correct = [poll.correct_option_id]
    if poll.type == "quiz" and not correct:
        # Bot API cannot copy a quiz without the answer key.
        return {
            "text": "Викторина · " + poll.question + "\n" + "\n".join("• " + opt.text for opt in poll.options)
        }
    if poll.media or poll.explanation_media or any(o.media for o in poll.options):
        return copy_content(message, label)
    result = poll.model_dump(
        include={
            "question",
            "question_entities",
            "type",
            "is_closed",
            "allows_multiple_answers",
            "description",
            "description_entities",
            "explanation",
            "explanation_entities",
        },
        exclude_none=True,
    )
    result["options"] = [
        o.model_dump(include={"text", "text_entities"}, exclude_none=True) for o in poll.options
    ]
    if correct:
        result["correct_option_ids"] = correct
    return {**result, "is_anonymous": True, "name": label}


def content(message: Message) -> dict | None:
    if message.text:
        return {
            "text": message.text,
            "entities": [e.model_dump(exclude_none=True) for e in message.entities or []],
        }
    if item := attachment(message):
        return media_content(message, item)
    if message.contact:
        contact = message.contact
        label = " ".join(filter(None, [contact.first_name, contact.last_name, contact.phone_number]))
        return {
            "name": "Контакт · " + label,
            **contact.model_dump(
                include={"phone_number", "first_name", "last_name", "vcard"}, exclude_none=True
            ),
        }
    if message.venue:
        venue = message.venue
        return {
            "name": f"Место · {venue.title} · {venue.address}",
            "latitude": venue.location.latitude,
            "longitude": venue.location.longitude,
            "address": venue.address,
            "title": venue.title,
        }
    if message.location:
        location = message.location
        return {
            "name": f"Геопозиция · {location.latitude:.5f}, {location.longitude:.5f}",
            "latitude": location.latitude,
            "longitude": location.longitude,
        }
    if message.poll:
        return poll_content(message, message.poll)
    if message.content_type in COPY_TYPES:
        label = COPY_TYPES[message.content_type]
        if message.dice:
            label = f"{message.dice.emoji} · {message.dice.value}"
        if message.checklist:
            label += " · " + message.checklist.title
        return copy_content(message, label)
    return None


async def download_file(bot: Bot, item) -> bytes | None:
    if (item.file_size or 0) > LIMIT:
        raise TooLarge
    info = await bot.get_file(item.file_id)
    if (info.file_size or 0) > LIMIT:
        raise TooLarge
    if not info.file_path:
        return None
    data = DownloadBuffer()
    await bot.download_file(info.file_path, destination=data)
    size = data.getbuffer().nbytes
    if size > LIMIT:
        raise TooLarge
    if not size or (info.file_size and size != info.file_size):
        return None
    return data.getvalue()


async def download(bot: Bot, message: Message) -> bytes | None:
    data = await download_file(bot, attachment(message))
    still = still_photo(message)
    if not data or not still:
        return data
    photo = await download_file(bot, still)
    if not photo:
        return None
    # Keep both halves of a Live Photo under one attachment reference.
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("photo.jpg", photo)
        archive.writestr("motion.mp4", data)
    return bundle.getvalue()
