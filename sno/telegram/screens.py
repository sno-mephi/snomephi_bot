"""A single replaceable navigation message, independent of correspondence."""

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardMarkup

from sno.sqlite.outbox import Outbox
from sno.telegram.api import METHODS, NETWORK_ERRORS, render

logger = logging.getLogger(__name__)

# A serializable reference in the outbox. Only this packaged asset may be opened.
ROLE_GUIDE = "asset:role-guide-v1"
ROLE_IMAGE = Path(__file__).with_name("roles.png")


def editable(body: dict) -> bool:
    # Telegram only accepts inline keyboards on edited messages.
    markup = body.get("reply_markup", {})
    return "text" in body and (not markup or "inline_keyboard" in markup)


async def edit(bot: Bot, chat: int, message: int, body: dict) -> int | None:
    try:
        if body.get("photo") == ROLE_GUIDE:
            result = await bot.edit_message_caption(
                chat_id=chat,
                message_id=message,
                caption=body["caption"],
                reply_markup=body.get("reply_markup"),
            )
        else:
            result = await bot.edit_message_text(chat_id=chat, message_id=message, **body)
        return message if isinstance(result, bool) else result.message_id
    except TelegramBadRequest as exc:
        description = exc.message.lower()
        if "message is not modified" in description:
            return message
        if "message to edit not found" in description or "message can't be edited" in description:
            return None
        raise


async def retire(bot: Bot, chat: int, message: int):
    """Only retire the previous bot-owned screen after its replacement was accepted."""
    try:
        await bot.delete_message(chat_id=chat, message_id=message)
    except TelegramBadRequest as exc:
        if "not found" in exc.message.lower():
            return
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat, message_id=message, reply_markup=InlineKeyboardMarkup(inline_keyboard=[])
            )
        except NETWORK_ERRORS as error:
            logger.warning("Cannot retire old keyboard: %s", type(error).__name__)
    except NETWORK_ERRORS as error:
        logger.warning("Cannot retire old screen: %s", type(error).__name__)


async def show(bot: Bot, outbox: Outbox, chat: int, request: dict) -> int:
    body = request["body"]
    message, previous = outbox.visible_screen(chat)
    source = request["source"]
    if not message and source and outbox.original_menu(chat, source):
        message = source
        previous = {"text": ""}
    # A new command, file or reply from the team can be below the current menu.
    anchor = max(request["after"], source or 0)
    if message and previous and message >= anchor:
        if previous == body:
            return message
        same_guide = previous.get("photo") == body.get("photo") == ROLE_GUIDE
        if same_guide or (editable(body) and editable(previous)):
            edited = await edit(bot, chat, message, body)
            if edited:
                return edited
    method, params = render(body)
    if body.get("photo") == ROLE_GUIDE:
        params["photo"] = FSInputFile(ROLE_IMAGE)
    result = await bot(METHODS[method](chat_id=chat, disable_notification=True, **params))
    if message and result.message_id != message:
        await retire(bot, chat, message)
    return result.message_id


async def show_history(bot: Bot, outbox: Outbox, chat: int, ticket: int, body: dict) -> int:
    # Only a successfully sent history panel may be edited, never the source card.
    message = outbox.history_message(chat, ticket)
    if message and (edited := await edit(bot, chat, message, body)):
        return edited
    result = await bot.send_message(chat_id=chat, disable_notification=True, **body)
    return result.message_id
