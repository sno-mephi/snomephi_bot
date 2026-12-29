"""Telegram controls for one ticket's history."""

from sno.application.access import Access, Role
from sno.application.history import History, Page
from sno.domain import Ticket, Unavailable
from sno.presentation import filename, short, summary
from sno.sqlite.roles import Directory
from sno.sqlite.tickets import Tickets
from sno.telegram.contacts import AUTHOR_BUTTON, contact_link, has_contact
from sno.telegram.context import HOME, Context, message_body


def for_delivery(directory: Directory, reader: int, number: int) -> History:
    if reader <= 0:
        raise Unavailable
    moderator = Access(directory.member(reader).roles).allows(Role.MODERATOR)
    return History.open(Tickets(directory.db), number, reader=reader, moderator=moderator)


def controls(num: int, page: Page):
    current, total = page.number, page.total
    nav = []
    if current > 2:
        nav.append(("⏮", f"page:{num}:1"))
    if current > 1:
        nav.append(("◀️", f"page:{num}:{current - 1}"))
    nav.append((f"{current}/{total}", f"page:{num}:{current}"))
    if current < total:
        nav.append(("▶️", f"page:{num}:{current + 1}"))
    if current + 1 < total:
        nav.append(("⏭", f"thread:{num}"))
    return nav


def display(ctx: Context, num: int, body, rows):
    ctx.outbox.show(ctx.chat, message_body(body, rows), ctx.after, ctx.source, history=num)


def show_page(ctx: Context, case: Ticket, page: Page):
    num = case.id
    lines = [f"№{num} · История · {case.alias or 'Без имени'}"]
    rows = []
    for index, item in enumerate(page.entries, 1):
        author = "СНО" if item.side == "team" else "Студент"
        text = summary(item)
        lines.append(f"{index}. {author} · {short(text, 220)}")
        if (
            "text" not in item.payload
            or len(text) > 220
            or item.payload.get("entities")
            or "\n" in item.payload["text"]
        ):
            label = "📎 " + filename(item, 25) if "text" not in item.payload else short(text, 25)
            rows.append([(f"{index}. {label}", f"entry:{num}:{item.id}")])
    if page.total > 1:
        rows.append(controls(num, page))
    rows.append([("📥 Скачать историю · HTML", f"export:{num}")])
    if ctx.access.allows(Role.MODERATOR) and has_contact(case):
        rows.append([(AUTHOR_BUTTON, contact_link(ctx.username, num))])
    dialog = ctx.conversations.for_ticket(num)
    if dialog and ctx.user in (dialog.student, dialog.responder):
        rows.append([(f"💬 Вернуться к №{num}", f"resume:{num}", "primary")])
    elif (
        case.person != ctx.user
        and ctx.access.allows(Role.MODERATOR)
        and case.status != "closed"
        and not case.assigned
    ):
        rows.append([("💬 Ответить", f"respond:{num}", "primary")])
    if case.person == ctx.user:
        rows.append([(f"‹ К обращению №{num}", f"case:{num}")])
    else:
        rows.append([("‹ Очередь", "inbox"), *HOME])
    display(ctx, num, "\n\n".join(lines), rows)


def navigate(ctx: Context, action: str, number: int, extra: int):
    if action == "part":
        if not ctx.private:
            raise Unavailable
        item = ctx.student.draft(number).part(extra)
        return ctx.say(item.payload, [("‹ Назад", f"preview:{number}")])
    if ctx.chat == ctx.team:
        ctx.access.require(Role.MODERATOR)
        History.open(ctx.staff.store, number, reader=ctx.user, moderator=True)
        ctx.redirect = f"https://t.me/{ctx.username}?start=history_{number}"
        return
    if not ctx.private:
        raise Unavailable
    history = History.open(
        ctx.staff.store, number, reader=ctx.user, moderator=ctx.access.allows(Role.MODERATOR)
    )
    if action == "entry":
        item, page = history.detail(extra)
        if ctx.user != history.ticket.person:
            ctx.audit("history_item", number, detail=str(item.id))
        return display(ctx, number, item.payload, [[("‹ Назад", f"page:{number}:{page}")]])
    if action == "export":
        through = history.store.count(number)
        if not through:
            raise Unavailable
        ctx.outbox.export(ctx.chat, number, through)
        if ctx.user != history.ticket.person:
            ctx.audit("history_export", number)
        return ctx.notice("Готовлю HTML с текстом и описаниями вложений")
    page = history.page(extra) if action == "page" else history.page(before=extra)
    if action == "thread" and ctx.user != history.ticket.person:
        ctx.audit("history_open", number)
    show_page(ctx, history.ticket, page)
