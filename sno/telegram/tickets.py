from sno.application.access import Role
from sno.domain import Unavailable
from sno.presentation import stamp
from sno.telegram.contacts import contact_case, contact_link
from sno.telegram.context import HOME, Context, queue
from sno.telegram.dialogs import (
    close_button,
    controls,
    ended,
    ensure_group_reply,
    invite,
    update_card,
)
from sno.telegram.drafts import draft
from sno.telegram.formatting import labeled

SUBJECTS = ["Конкурс «Признание»", "Кружки и проекты", "Мероприятия", "Конференции", "Другое"]
STATUS = {
    "draft": "черновик",
    "open": "ждёт ответа",
    "working": "в работе",
    "answered": "есть ответ",
    "closed": "закрыто",
}


def submit(ctx: Context, num: int, version: int):
    if ctx.state == f"write:{num}":
        count = version  # Review created before versioned callbacks were introduced.
    elif ctx.state == f"write:{num}:{version}":
        count = None
    else:
        raise Unavailable
    if ctx.conversations.for_ticket(num):
        return draft(ctx, num)
    case, drafts = ctx.student.submit(num, count)
    ctx.state_to()
    ctx.say(
        f"✓ Вопрос №{num} принят. Ответ придёт в этот чат.",
        [("Дополнить", f"write:{num}"), ("Статус", f"case:{num}")],
        HOME,
    )
    original = ctx.outbox.card(ctx.team, num)
    heading = (
        f"№{num} · {case.topic} · {case.alias or 'Без имени'}"
        if not original
        else f"↪ №{num} · {case.alias or 'Без имени'}"
    )
    rows = controls(case, assigned=bool(case.assigned)) if not original else []
    first, *rest = drafts
    combined = labeled(first.payload, heading)
    if combined is None:
        rest.insert(0, first)
    queue(ctx.outbox, ctx.team, combined or heading, rows, ticket=num, reply=original)
    for part in rest:
        queue(
            ctx.outbox, ctx.team, labeled(part.payload, f"№{num}") or part.payload, ticket=num, reply=original
        )


def mine(ctx: Context, page=0):
    cases = ctx.student.mine(page)
    rows = [[(f"№{r.id} · {r.topic} · {STATUS[r.status]}", f"case:{r.id}")] for r in cases[:8]]
    nav = []
    if page:
        nav.append(("‹ Новее", f"mine:{page - 1}"))
    if len(cases) > 8:
        nav.append(("Старее ›", f"mine:{page + 1}"))
    ctx.say(
        "Мои обращения" if cases else "У вас пока нет обращений.",
        *rows,
        nav,
        [("Задать вопрос", "ask")],
        HOME,
    )


def show_case(ctx: Context, num):
    case = ctx.student.owned(num)
    if case.status == "draft":
        return draft(ctx, num)
    ctx.state_to()
    if dialog := ctx.conversations.for_ticket(num):
        return ctx.say(
            f"№{num} · {case.topic}",
            [("💬 Продолжить диалог", f"resume:{num}")],
            [("История", f"thread:{num}"), close_button(dialog)],
            HOME,
        )
    failure = ctx.outbox.failed(num, ctx.team)
    text = f"№{num} · {case.topic}\nСтатус — {STATUS[case.status]}\nОбновлено {stamp(case.updated)} МСК."
    if failure:
        text += "\nЕсть ошибка доставки команде. Свяжитесь с СНО через sno@mephi.ru."
    ctx.say(
        text,
        [("История", f"thread:{num}")],
        [("Дополнить", f"write:{num}")] if case.status != "closed" else [],
        HOME,
    )


def team_reply(ctx: Context, num, payload, file, message_id):
    if ctx.conversations.for_ticket(num):
        return
    entry = ctx.staff.draft_reply(num, payload, file)
    queue(
        ctx.outbox,
        ctx.team,
        f"Отправить ваш ответ по обращению №{num}? Студент получит его от имени СНО.",
        [[("Отправить", f"answer:{entry}"), ("Отменить", f"drop:{entry}")]],
        reply=message_id,
    )


def inbox(ctx: Context, page=0):
    ctx.access.require(Role.MODERATOR)
    cases = ctx.staff.inbox(page)
    rows = [[(f"№{c.id} · {c.topic} · {STATUS[c.status]}", f"thread:{c.id}")] for c in cases[:8]]
    nav = []
    if page:
        nav.append(("‹ Назад", f"inbox:{page - 1}"))
    if len(cases) > 8:
        nav.append(("Далее ›", f"inbox:{page + 1}"))
    if ctx.private:
        ctx.state_to()
    ctx.say(
        "Открытые обращения · сначала самые ранние" if cases else "Открытых обращений нет.",
        *rows,
        nav,
        [("‹ Управление", "admin")] if ctx.private else [],
        moderator_only=True,
    )


def team_action(ctx: Context, action, num):
    if action == "inbox":
        return inbox(ctx, num)
    if action == "talk":
        return invite(ctx, num)
    if action == "contact":
        contact_case(ctx.staff.store, ctx.access, num)
        ctx.audit("contact_request", num)
        ctx.redirect = contact_link(ctx.username, num)
        return
    if action == "drop":
        ctx.staff.cancel_reply(num)
        return finish_reply(ctx, "Ответ отменён")
    if action == "answer":
        pending = ctx.staff.store.pending_reply(num, ctx.user)
        ensure_group_reply(ctx, pending.ticket)
        case, item = ctx.staff.reply(num)
        ctx.audit("ticket_reply", case.id)
        header = f"СНО · Вопрос №{case.id}"
        response = labeled(item.payload, header)
        if response is None:
            queue(ctx.outbox, case.person, header, ticket=case.id)
        queue(
            ctx.outbox,
            case.person,
            response or item.payload,
            [[("Ответить", f"write:{case.id}"), ("История", f"thread:{case.id}")]],
            ticket=case.id,
        )
        update_card(ctx, case.id, assigned=bool(case.assigned))
        return finish_reply(ctx, "✓ Ответ принят к отправке")
    if action == "take":
        case = ctx.staff.take(num)
        ctx.audit("ticket_take", num)
        queue(ctx.outbox, case.person, f"Команда СНО взяла обращение №{num} в работу.", ticket=num)
        ctx.notice("В работе")
        update_card(ctx, num, assigned=True)
    elif action == "close":
        dialog = ctx.conversations.for_ticket(num)
        case = ctx.staff.close(num)
        ctx.audit("ticket_close", num)
        if dialog:
            ctx.conversations.store.finish(num)
            ended(ctx, dialog)
        else:
            queue(
                ctx.outbox,
                case.person,
                f"✓ Вопрос №{num} закрыт. Спасибо!",
                [[("Новый вопрос", "ask")]],
                ticket=num,
            )
        ctx.notice("Закрыто")
        update_card(ctx, num, closed=True)


def finish_reply(ctx: Context, message: str):
    ctx.notice(message)
    ctx.outbox.enqueue(ctx.chat, "deleteMessage", {"message_id": ctx.source})
