"""Moderator access to the Telegram profile attached to a signed question."""

import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import ChatFullInfo

from sno.application.access import Access, Role
from sno.application.history import HistoryStore
from sno.domain import Status, Ticket, Unavailable
from sno.telegram.context import Context, message_body

AUTHOR_BUTTON = "Автор"
CONTACT_START = re.compile(r"/start(?:@\w+)? contact_([0-9]{1,16})")


def has_contact(case: Ticket) -> bool:
    return case.status != Status.DRAFT and case.alias.strip().casefold() not in ("", "без имени")


def contact_case(store: HistoryStore, access: Access, number: int) -> Ticket:
    access.require(Role.MODERATOR)
    case = store.get(number)
    if not has_contact(case):
        raise Unavailable
    return case


def contact_link(bot_username: str, number: int) -> str:
    return f"https://t.me/{bot_username}?start=contact_{number}"


async def lookup(bot: Bot, person: int) -> ChatFullInfo | None:
    try:
        return await bot.get_chat(person)
    except (TelegramBadRequest, TelegramForbiddenError):
        return None


def show_author(ctx: Context, number: int, profile: ChatFullInfo | None):
    case = contact_case(ctx.staff.store, ctx.access, number)
    if ctx.state.startswith("live:"):
        ctx.state_to()
    text = f"Профиль автора · №{number}\n{case.alias}"
    rows = []
    if not profile or profile.id != case.person:
        text += "\n\nTelegram не предоставил данные профиля. Ответить можно через бота."
        result = "unavailable"
    elif profile.username:
        rows.append([(f"@{profile.username}", f"https://t.me/{profile.username}")])
        result = "username"
    elif profile.has_private_forwards:
        text += "\n\nАвтор ограничил доступ к профилю. Ответить можно через бота."
        result = "private"
    else:
        rows.append([("Открыть профиль", f"tg://user?id={case.person}")])
        result = "id"
    ctx.audit("contact_details", number, outcome=result)
    rows.append([("‹ К истории", f"thread:{number}")])
    ctx.outbox.show(ctx.chat, message_body(text, rows), ctx.after, ctx.source, profile=number)
