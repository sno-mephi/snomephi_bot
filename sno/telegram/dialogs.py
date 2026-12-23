"""Private, two-way chat. The group is only the entry point and status board."""

import time

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove
from aiogram.utils.formatting import BlockQuote, Bold

from sno.application.access import Role
from sno.domain import Dialog, Ticket, Unavailable
from sno.presentation import short, summary
from sno.sqlite.audit import record
from sno.sqlite.tickets import Tickets
from sno.telegram.api import keyboard
from sno.telegram.contacts import AUTHOR_BUTTON, has_contact
from sno.telegram.context import HOME, Context, queue
from sno.telegram.formatting import formatted, labeled

END = "Завершить диалог"
PAUSE = "⏸ Пауза"
CONTINUE = "▶ Продолжить"


def dialog_keyboard(*, paused=False):
    markup = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=CONTINUE if paused else PAUSE), KeyboardButton(text=END)]],
        is_persistent=True,
        resize_keyboard=True,
        input_field_placeholder="Диалог на паузе" if paused else "Сообщение собеседнику",
    )
    return markup.model_dump(exclude_none=True)


def pause(ctx: Context):
    if not ctx.conversations.active():
        return ctx.say({"text": "Диалог уже завершён. /menu", "reply_markup": {"remove_keyboard": True}})
    ctx.state_to()
    ctx.say(
        {
            "text": "Диалог на паузе. Чтобы вернуться, нажмите «Продолжить».\n/menu — главное меню.",
            "reply_markup": dialog_keyboard(paused=True),
        }
    )


def controls(case: Ticket, *, closed=False, responder="", assigned=False):
    num = case.id
    contact = [(AUTHOR_BUTTON, f"contact:{num}")] if has_contact(case) else []
    if closed:
        return [[(f"✓ Закрыто · История №{num}", f"thread:{num}"), *contact]]
    title = f"💬 Отвечает {short(responder, 24)}" if responder else "💬 Ответить"
    if assigned and not responder:
        title = "💬 Продолжить в личке"
    return [
        [(title, f"talk:{num}", "primary")],
        [("История", f"thread:{num}"), *contact, ("Закрыть", f"close:{num}")],
    ]


def release_responder(store, outbox, team: int, person: int, *, actor: int | None = None):
    dialog, numbers = store.release_responder(person)
    for ticket in numbers:
        record(outbox.db, int(time.time()), actor, "ticket_requeue", ticket, detail=str(person))
        refresh_card(outbox, team, ticket)
    if dialog:
        for participant in (dialog.student, person):
            queue(
                outbox,
                participant,
                {
                    "text": f"Диалог №{dialog.ticket} остановлен. Вопрос снова в очереди СНО. История сохранена.",
                    "reply_markup": {"remove_keyboard": True},
                },
            )


def update_card(ctx: Context, num: int, **status):
    refresh_card(ctx.outbox, ctx.team, num, **status)


def refresh_card(outbox, team, num, **status):
    message = outbox.card(team, num)
    if message:
        case = Tickets(outbox.db).get(num)
        outbox.enqueue(
            team,
            "editMessageReplyMarkup",
            {"message_id": message, "reply_markup": keyboard(*controls(case, **status))},
        )


def invite(ctx: Context, num: int):
    if ctx.outbox.ticket_for_reply(ctx.team, ctx.source) != num:
        raise Unavailable
    ctx.conversations.invite(num)
    ctx.redirect = f"https://t.me/{ctx.username}?start=talk_{num}"


def chat(ctx: Context, number: int | None = None):
    current = ctx.conversations.active()
    if current and (not number or current.ticket == number):
        return resume(ctx, current.ticket)
    invited = ctx.conversations.store.invited(ctx.user, ctx.now)
    if not invited or (number and number != invited):
        return ctx.say("Нет активного диалога. Для ответа нажмите «💬 Ответить» в группе.", HOME)
    ctx.access.require(Role.MODERATOR)
    case = ctx.conversations.preview(invited)
    recent = ctx.staff.recent(invited, 4)
    quote = "\n".join(
        f"{'СНО' if item.side == 'team' else 'Студент'} · {short(summary(item), 250)}" for item in recent
    )
    ctx.state_to()
    ctx.say(
        formatted(
            Bold(f"Вопрос №{invited} · {case.topic}"),
            "\n",
            case.alias or "Без имени",
            "\n\n",
            BlockQuote(quote),
            "\n\nПосле подключения ваши сообщения сразу получит студент. История доступна команде.",
        ),
        [("💬 Начать диалог", f"begin:{invited}", "primary")],
        HOME,
    )


def enter(ctx: Context, dialog: Dialog):
    ctx.state_to(f"live:{dialog.ticket}:{ctx.now + 1800}")
    other = "команде СНО" if ctx.user == dialog.student else "студенту"
    body = formatted(
        Bold(f"💬 Диалог №{dialog.ticket}"),
        "\n\n",
        f"Ваши сообщения сразу уходят {other}. История доступна команде.\n\n"
        "Завершить диалог можно кнопкой под полем ввода или командой /end.",
    )
    ctx.say({**body, "reply_markup": dialog_keyboard()})


def resume(ctx: Context, number: int):
    enter(ctx, ctx.conversations.require(number))


def begin(ctx: Context, number: int):
    dialog = ctx.conversations.begin(number)
    ctx.audit("ticket_begin", number)
    update_card(ctx, number, responder=ctx.profile)
    queue(
        ctx.outbox,
        dialog.student,
        f"💬 Команда СНО на связи по вопросу №{number}.\nНажмите «Ответить», чтобы перейти в диалог.",
        [[("💬 Ответить", f"resume:{number}", "primary"), ("Завершить", f"end:{number}")]],
        ticket=number,
    )
    enter(ctx, dialog)


def relay(ctx: Context, number: int, expires: int, payload: dict, file: int | None):
    if ctx.now >= expires:
        return hold(ctx, number, payload, file)
    peer = ctx.conversations.relay(number, payload, file)
    ctx.state_to(f"live:{number}:{ctx.now + 1800}")
    deliver_to_peer(ctx, number, peer, payload)


def hold(ctx: Context, number: int, payload: dict, file: int | None):
    items, overflow = ctx.conversations.hold(number, payload, file)
    last = items[-1].id
    ctx.state_to(f"held:{number}:{last}")
    lines = "\n".join(short(summary(item), min(240, 800 // len(items))) for item in items)
    hint = "Последнее сообщение не добавлено. Лимит — 10." if overflow else "Сообщение ещё не отправлено."
    ctx.say(
        formatted(Bold(f"Отправить в диалог №{number}?"), "\n\n", BlockQuote(lines), "\n\n", hint),
        [("Отправить и продолжить", f"release:{number}:{last}", "primary")],
        [("Отменить", "home")],
    )


def release(ctx: Context, number: int, last: int):
    if ctx.state != f"held:{number}:{last}":
        raise Unavailable
    dialog, items = ctx.conversations.release(number, last)
    enter(ctx, dialog)
    for item in items:
        deliver_to_peer(ctx, number, dialog.peer(ctx.user), item.payload)


def deliver_to_peer(ctx: Context, number: int, peer: int, payload: dict):
    if ctx.people.in_dialog(peer, number, ctx.now):
        # Also upgrade already-open chats and restore the keyboard after a service notice.
        _, panel = ctx.outbox.visible_screen(peer)
        if not (panel or {}).get("reply_markup", {}).get("keyboard"):
            payload = {**payload, "reply_markup": dialog_keyboard()}
        return queue(ctx.outbox, peer, payload, ticket=number)
    heading = f"💬 Диалог №{number}"
    content = labeled(payload, heading)
    if content is None:
        queue(ctx.outbox, peer, heading, ticket=number)
        content = payload
    queue(ctx.outbox, peer, content, [[("💬 Ответить", f"resume:{number}")]], ticket=number)


def confirm_end(ctx: Context, number: int):
    dialog = ctx.conversations.active()
    if not dialog or (number and number != dialog.ticket):
        return ctx.say("Нет активного диалога.", HOME)
    num = dialog.ticket
    ctx.state_to()
    ctx.say(
        f"Завершить диалог №{num}? Переписка сохранится.",
        [("Завершить", f"finish:{num}"), ("Продолжить", f"resume:{num}")],
    )


def finish(ctx: Context, number: int):
    dialog = ctx.conversations.finish(number)
    if ctx.user == dialog.student:
        record(ctx.people.db, ctx.now, None, "ticket_close", number, detail="Автор обращения")
    else:
        ctx.audit("ticket_close", number)
    update_card(ctx, number, closed=True)
    ended(ctx, dialog, ctx.user)
    ctx.state_to()
    ctx.say(closed_message(number))


def closed_message(number: int):
    return {
        "text": f"✓ Диалог №{number} завершён.\n/menu — главное меню.",
        "reply_markup": ReplyKeyboardRemove().model_dump(exclude_none=True),
    }


def ended(ctx: Context, dialog: Dialog, by: int | None = None):
    for person in (dialog.student, dialog.responder):
        if person != by:
            queue(ctx.outbox, person, closed_message(dialog.ticket), ticket=dialog.ticket)


def ensure_group_reply(ctx: Context, number: int):
    if ctx.conversations.for_ticket(number):
        raise Unavailable
