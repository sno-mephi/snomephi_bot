"""Translate between the persisted outbox format and aiogram's Bot API methods."""

from aiogram import methods
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientError

from sno.telegram.limits import validate

SEND = {
    "text": methods.SendMessage,
    "live_photo": methods.SendLivePhoto,
    "photo": methods.SendPhoto,
    "animation": methods.SendAnimation,
    "video_note": methods.SendVideoNote,
    "sticker": methods.SendSticker,
    "phone_number": methods.SendContact,
    "address": methods.SendVenue,
    "latitude": methods.SendLocation,
    "question": methods.SendPoll,
    "from_chat_id": methods.CopyMessage,
    "document": methods.SendDocument,
    "video": methods.SendVideo,
    "audio": methods.SendAudio,
    "voice": methods.SendVoice,
}
METHODS = {
    cls.__api_method__: cls
    for cls in (
        *SEND.values(),
        methods.EditMessageText,
        methods.EditMessageReplyMarkup,
        methods.DeleteMessage,
    )
}
NETWORK_ERRORS = (TelegramAPIError, ClientError, OSError)


def render(payload):
    kind = next(name for name in SEND if name in payload)
    params = {k: v for k, v in payload.items() if k not in ("uid", "name", "snapshot")}
    return SEND[kind].__api_method__, params


def keyboard(*rows):
    buttons = [
        [
            InlineKeyboardButton(text=title, url=action)
            if action.startswith(("https://", "tg://user?id="))
            else InlineKeyboardButton(text=title, callback_data=action, style=style[0] if style else None)
            for title, action, *style in row
        ]
        for row in rows
        if row
    ]
    markup = InlineKeyboardMarkup(inline_keyboard=buttons).model_dump(
        exclude_none=True, exclude_defaults=True
    )
    validate({"reply_markup": markup})
    return markup
