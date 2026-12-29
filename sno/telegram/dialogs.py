"""Private conversations. Each person explicitly chooses where to send their next reply."""

import time

from aiogram.utils.formatting import BlockQuote, Bold

from sno.application.access import Access, Role
from sno.application.dialogs import PAGE_SIZE, UNDO_SECONDS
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


def peer_label(ctx: Context, dialog: Dialog, case: Ticket) -> str:
    return "Команда СНО" if ctx.user == dialog.student else case.alias or "Без имени"


def close_button(dialog: Dialog):
    return (f"✕ Закрыть №{dialog.ticket}", f"end:{dialog.ticket}:{dialog.version}")


def undo_row(ctx: Context):
    recent = ctx.conversations.store.recent_close(ctx.user, ctx.now)
    if not recent:
        return []
    number, token = recent
    return [(f"↩ Отменить закрытие №{number}", f"undo:{number}:{token}")]


def choices(ctx: Context, page=0, *, closing=False):
    items = ctx.conversations.page(page)
    ctx.state_to()
    if not items:
        if page:
            return choices(ctx, closing=closing)
        return ctx.say("Нет открытых диалогов.", undo_row(ctx), [("Мои обращения", "mine")], HOME)
    rows = []
    for dialog in items[:PAGE_SIZE]:
        case = ctx.staff.store.get(dialog.ticket)
        who = peer_label(ctx, dialog, case)
        label = f"№{case.id} · {short(who, 18)} · {short(case.topic, 18)}"
        rows.append([(label, f"dialog:{case.id}")])
    nav = []
    action = "closing" if closing else "chats"
    if page:
        nav.append(("‹ Назад", f"{action}:{page - 1}"))
    if len(items) > PAGE_SIZE:
        nav.append(("Далее ›", f"{action}:{page + 1}"))
    title = "Какое обращение закрыть?" if closing else "Открытые диалоги"
    ctx.say(
        formatted(Bold(title), "\nВыберите обращение. Сообщения пока никому не уходят."),
        *rows,
        nav,
        undo_row(ctx),
        HOME,
        moderator_only=any(item.responder == ctx.user for item in items),
    )


def detail(ctx: Context, number: int):
    dialog = ctx.conversations.require(number)
    case = ctx.staff.store.get(number)
    recent = ctx.staff.recent(number, 1)
    ctx.state_to()
    who = peer_label(ctx, dialog, case)
    last = short(summary(recent[0]), 220) if recent else "Нет сообщений"
    ctx.say(
        formatted(Bold(f"№{number} · {case.topic}"), "\n", who, "\n\n", BlockQuote(last)),
        [(f"💬 Ответить в №{number}", f"resume:{number}", "primary")],
        [("История", f"thread:{number}"), close_button(dialog)],
        [("‹ Диалоги", "chats"), ("В меню", "home")],
        moderator_only=ctx.user == dialog.responder,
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
    dialogs, numbers = store.release_responder(person)
    for ticket in numbers:
        record(outbox.db, int(time.time()), actor, "ticket_requeue", ticket, detail=str(person))
        refresh_card(outbox, team, ticket)
    for dialog in dialogs:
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
    if not ctx.conversations.for_ticket(num):
        ctx.conversations.invite(num)
    else:
        ctx.conversations.require(num)
    ctx.redirect = f"https://t.me/{ctx.username}?start=talk_{num}"


def chat(ctx: Context, number: int | None = None):
    if number and ctx.conversations.for_ticket(number):
        return resume(ctx, number)
    invited = ctx.conversations.store.invited(ctx.user, ctx.now)
    if not number and not invited:
        items = ctx.conversations.page()
        if len(items) == 1:
            return resume(ctx, items[0].ticket)
        return choices(ctx)
    if not invited or (number and number != invited):
        ctx.state_to()
        return ctx.say("Приглашение устарело. Откройте вопрос в группе ещё раз.", HOME)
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
        moderator_only=True,
    )


def enter(ctx: Context, dialog: Dialog):
    ctx.state_to(f"live:{dialog.ticket}:{ctx.now + 1800}")
    case = ctx.staff.store.get(dialog.ticket)
    who = peer_label(ctx, dialog, case)
    ctx.say(
        formatted(
            Bold(f"💬 Диалог №{dialog.ticket} · {case.topic}"),
            "\n",
            who,
            "\n\nСообщения сразу уходят собеседнику. История доступна команде.\n"
            "/menu — выйти из переписки · /end — закрыть обращение.",
        ),
        [("← В меню", "home"), close_button(dialog)],
        [("Сменить диалог", "chats")] if len(ctx.conversations.page()) > 1 else [],
        moderator_only=ctx.user == dialog.responder,
    )


def resume(ctx: Context, number: int):
    enter(ctx, ctx.conversations.require(number))


def begin(ctx: Context, number: int):
    dialog = ctx.conversations.begin(number, ctx.update_id)
    ctx.audit("ticket_begin", number)
    update_card(ctx, number, responder=ctx.profile)
    queue(
        ctx.outbox,
        dialog.student,
        f"💬 Команда СНО на связи по вопросу №{number}.\nНажмите «Ответить», чтобы перейти в диалог.",
        [[("💬 Ответить", f"resume:{number}", "primary"), close_button(dialog)]],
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
    dialog = ctx.conversations.require(number)
    case = ctx.staff.store.get(number)
    who = peer_label(ctx, dialog, case)
    ctx.say(
        formatted(Bold(f"Отправить в диалог №{number}?"), "\n", who, "\n\n", BlockQuote(lines), "\n\n", hint),
        [("Отправить и продолжить", f"release:{number}:{last}", "primary")],
        [("Отменить", "home")],
        moderator_only=ctx.user == dialog.responder,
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
        return queue(ctx.outbox, peer, payload, ticket=number)
    heading = f"💬 Диалог №{number}"
    content = labeled(payload, heading)
    if content is None:
        queue(ctx.outbox, peer, heading, ticket=number)
        content = payload
    queue(ctx.outbox, peer, content, [[("💬 Ответить", f"resume:{number}")]], ticket=number)


def end_current(ctx: Context):
    if ctx.state.startswith("held:") or (
        ctx.state.startswith("live:") and int(ctx.state.split(":")[2]) > ctx.now
    ):
        dialog = ctx.conversations.require(int(ctx.state.split(":")[1]))
    else:
        items = ctx.conversations.page()
        if len(items) != 1 or undo_row(ctx):
            return choices(ctx, closing=True)
        dialog = items[0]
    return finish(ctx, dialog.ticket, dialog.version)


def log_change(ctx: Context, dialog: Dialog, action: str):
    if ctx.user == dialog.student:
        record(ctx.people.db, ctx.now, None, action, dialog.ticket, detail="Автор обращения")
    else:
        ctx.audit(action, dialog.ticket)


def finish(ctx: Context, number: int, version: int):
    dialog = ctx.conversations.finish(number, version, ctx.update_id)
    log_change(ctx, dialog, "ticket_close")
    update_card(ctx, number, closed=True)
    ended(ctx, dialog, ctx.user)
    ctx.state_to()
    ctx.say(
        formatted(
            Bold(f"✓ Обращение №{number} закрыто"),
            f"\nИстория сохранена. Закрытие можно отменить в течение {UNDO_SECONDS} секунд.",
        ),
        [("↩ Отменить закрытие", f"undo:{number}:{ctx.update_id}")],
        [("История", f"thread:{number}"), ("Главное меню", "home")],
    )


def undo(ctx: Context, number: int, token: int):
    try:
        case = ctx.staff.store.get(number)
        if not case.assigned or not Access(ctx.directory.member(case.assigned).roles).allows(Role.MODERATOR):
            raise Unavailable
        dialog = ctx.conversations.undo(number, token, ctx.update_id)
    except Unavailable:
        return ctx.notice("Закрытие уже нельзя отменить. Проверьте статус в меню.")
    log_change(ctx, dialog, "ticket_reopen")
    update_card(ctx, number, responder=ctx.directory.member(dialog.responder).name)
    queue(
        ctx.outbox,
        dialog.peer(ctx.user),
        f"Обращение №{number} снова открыто.",
        [[(f"💬 Ответить в №{number}", f"resume:{number}")]],
        ticket=number,
    )
    ctx.notice(f"Обращение №{number} снова открыто")
    detail(ctx, number)


def ended(ctx: Context, dialog: Dialog, by: int | None = None):
    for person in (dialog.student, dialog.responder):
        if person != by:
            queue(
                ctx.outbox,
                person,
                f"✓ Обращение №{dialog.ticket} закрыто. История сохранена.",
                [[("История", f"thread:{dialog.ticket}"), ("Главное меню", "home")]],
                ticket=dialog.ticket,
            )


def ensure_group_reply(ctx: Context, number: int):
    if ctx.conversations.for_ticket(number):
        raise Unavailable
