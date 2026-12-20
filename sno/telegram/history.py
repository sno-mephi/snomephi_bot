"""Telegram controls for one ticket's history."""

from sno.application.history import History, Page
from sno.domain import Ticket, Unavailable
from sno.presentation import filename, short, summary
from sno.telegram.context import Context, message_body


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
    if ctx.private:
        ctx.say(body, *rows)
    else:
        ctx.outbox.history(ctx.chat, num, message_body(body, rows))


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
    label = "📥 Скачать историю · HTML" if ctx.private else "📥 Отправить HTML в группу"
    rows.append([(label, f"export:{num}")])
    if ctx.private:
        rows.append([(f"‹ К обращению №{num}", f"case:{num}")])
    elif case.status != "closed":
        rows.append([("💬 Ответить", f"talk:{num}")])
    display(ctx, num, "\n\n".join(lines), rows)


def navigate(ctx: Context, action: str, number: int, extra: int):
    if action == "part":
        if not ctx.private:
            raise Unavailable
        item = ctx.student.draft(number).part(extra)
        return ctx.say(item.payload, [("‹ Назад", f"preview:{number}")])
    if not ctx.private and ctx.chat != ctx.team:
        raise Unavailable
    history = History.open(ctx.staff.store, number, reader=ctx.chat, team=ctx.team)
    if action == "entry":
        item, page = history.detail(extra)
        return display(ctx, number, item.payload, [[("‹ Назад", f"page:{number}:{page}")]])
    if action == "export":
        through = history.store.count(number)
        if not through:
            raise Unavailable
        ctx.outbox.export(ctx.chat, number, through)
        return ctx.notice("Готовлю HTML с текстом и описаниями вложений для этого чата")
    page = history.page(extra) if action == "page" else history.page(before=extra)
    show_page(ctx, history.ticket, page)
