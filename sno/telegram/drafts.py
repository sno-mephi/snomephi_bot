"""One review message for the student's question, including inline corrections."""

from aiogram.utils.formatting import BlockQuote, Bold, Text

from sno.application.tickets import MAX_PARTS, Draft
from sno.domain import Entry, Status, Unavailable
from sno.presentation import file_label, short, summary
from sno.telegram.composer import Composition
from sno.telegram.context import FILE_HELP, HOME, Context
from sno.telegram.formatting import formatted


def excerpt(item: Entry, limit: int) -> Text:
    body = Composition(item.payload)
    if not body.media:
        return BlockQuote(short(body.text, limit))
    title = Bold("📎 ", file_label(item))
    return Text(title, "\n", short(body.text, limit)) if body.text else title


def review(draft: Draft) -> dict:
    case = draft.ticket
    count = len(draft.entries)
    title = (
        "Проверьте вопрос перед отправкой"
        if case.status == Status.DRAFT
        else f"Дополнение к вопросу №{case.id}"
    )
    parts = [Bold(title)]
    if case.topic != "Другое":
        parts.append(Text("\n", case.topic))
    parts.append(Text("\nОт кого · ", case.alias or "Без имени"))
    for item in draft.entries:
        parts.append(Text("\n\n", excerpt(item, 800 // count)))
    if draft.overflow:
        parts.append(Text("\n\n", Bold("Последнее сообщение не добавлено. Удалите одно из предыдущих.")))
    elif count == MAX_PARTS:
        parts.append(Text("\n\nВ вопросе уже 10 сообщений. Чтобы добавить ещё одно, удалите лишнее."))
    else:
        parts.append(Text("\n\nМожно дописать вопрос или прикрепить ещё файл прямо в чате."))
    return formatted(*parts)


def draft(ctx: Context, num: int, payload=None, file=None):
    if ctx.conversations.for_ticket(num):
        ctx.student.owned(num)
        return ctx.say(f"По вопросу №{num} уже идёт диалог.", [("💬 Продолжить", f"resume:{num}")], HOME)
    current = ctx.student.draft(num, payload, file)
    # Bind confirmation to this review, even when replacing a file keeps the count unchanged.
    version = ctx.update_id + MAX_PARTS
    count = len(current.entries)
    ctx.state_to(f"write:{num}:{version}" if count else f"append:{num}")
    cancel = [("Отменить", f"discard:{num}")]
    if not count:
        return ctx.say(f"Что добавить к вопросу №{num}?\n\n{FILE_HELP}", cancel, HOME)
    if current.ticket.status == Status.DRAFT:
        cancel.insert(0, ("Как подписать?", f"alias:{num}"))
    actions = [("✏️ Изменить", f"revise:{num}")]
    if count < MAX_PARTS:
        actions.insert(0, ("📎 Дослать файл", f"attach:{num}"))
    ctx.say(
        review(current),
        [("Отправить в тестовую беседу", f"send:{num}:{version}", "primary")],
        actions,
        cancel,
    )


def edit_menu(ctx: Context, num: int, entry_id: int):
    current = ctx.student.draft(num)
    if not current.entries:
        raise Unavailable
    back = [("‹ К вопросу", f"write:{num}")]
    if not entry_id and len(current.entries) > 1:
        rows = [
            [(f"{i}. {short(summary(item), 30)}", f"revise:{num}:{item.id}")]
            for i, item in enumerate(current.entries, 1)
        ]
        return ctx.say("Что изменить?", *rows, back)
    item = current.part(entry_id) if entry_id else current.entries[0]
    target = f"{num}:{item.id}"
    body = Composition(item.payload)
    if not body.media and len(current.entries) == 1 and len(body.text) <= 800:
        return prompt(ctx, "reword", num, item.id)
    rows = []
    if body.media:
        label = "Изменить подпись" if body.text else "Добавить подпись"
        rows.append([("Открыть", f"part:{target}")])
        replace = [("Заменить файлом", f"refile:{target}")]
        if body.captionable:
            replace = [(label, f"reword:{target}"), ("Заменить файл", f"refile:{target}")]
        rows.append(replace)
        if body.text:
            rows.append([("Убрать подпись", f"uncaption:{target}")])
    else:
        rows.append([("Показать целиком", f"part:{target}"), ("Изменить текст", f"reword:{target}")])
    if len(current.entries) > 1:
        rows.append([("Удалить из вопроса", f"omit:{target}")])
    ctx.say(formatted(excerpt(item, 800)), *rows, back)


def prompt(ctx: Context, action: str, num: int, entry_id: int):
    item = ctx.student.draft(num).part(entry_id)
    body = Composition(item.payload)
    media = body.media
    if action == "reword" and media and not body.captionable:
        raise Unavailable
    if action == "refile" and not media:
        raise Unavailable
    hint = "Пришлите новую подпись." if media else "Пришлите новый текст вопроса."
    if action == "refile":
        hint = "Пришлите один файл до 20 МБ. Старая подпись сохранится, если она есть."
    ctx.state_to(f"{action}:{num}:{entry_id}")
    ctx.say(formatted(Bold(hint), "\n\n", excerpt(item, 800)), [("‹ Отменить правку", f"write:{num}")])


def change(ctx: Context, action: str, num: int, entry_id: int, payload: dict, file, album: bool):
    body = Composition(ctx.student.draft(num).part(entry_id).payload)
    try:
        if album:
            raise ValueError("Для замены пришлите один файл.")
        replacement = body.change_media(payload) if action == "refile" else body.change_text(payload)
    except ValueError as exc:
        return ctx.say(str(exc), [("‹ Отменить правку", f"write:{num}")])
    ctx.student.change_part(num, entry_id, replacement, file)
    draft(ctx, num)


def draft_action(ctx: Context, action: str, num: int, extra: int):
    if action in ("write", "preview"):
        return draft(ctx, num)
    if action == "attach":
        ctx.student.draft(num)
        if not ctx.state.startswith(f"write:{num}:"):
            draft(ctx, num)
        return ctx.notice("Нажмите скрепку у поля ввода и отправьте файл до 20 МБ. Он добавится к вопросу.")
    if action == "revise":
        return edit_menu(ctx, num, extra)
    if action in ("reword", "refile"):
        return prompt(ctx, action, num, extra)
    if action == "omit":
        ctx.student.remove_part(num, extra)
    elif action == "uncaption":
        item = ctx.student.draft(num).part(extra)
        if "uid" not in item.payload:
            raise Unavailable
        ctx.student.change_part(num, extra, {**item.payload, "caption": "", "caption_entities": []}, None)
    draft(ctx, num)
