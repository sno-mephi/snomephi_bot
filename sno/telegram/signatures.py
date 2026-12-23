"""NULL follows Telegram, an empty string explicitly hides the name."""

from sno.domain import Status, Unavailable
from sno.telegram.context import HOME, Context
from sno.telegram.drafts import draft


def signature(ctx: Context) -> str:
    saved = ctx.people.alias(ctx.user)
    return ctx.profile if saved is None else saved


def name_prompt(ctx: Context):
    ctx.state_to("name")
    ctx.say(
        "Как к вам обращаться?\n\nПришлите имя, ФИО или псевдоним одной строкой. "
        "Команда увидит эту подпись в новых вопросах. У подписанного вопроса модераторы могут открыть ваш профиль.\n\n"
        f"В Telegram вы подписаны как {ctx.profile}.",
        [("Имя из Telegram", "usename"), ("Без имени", "hidename")],
        HOME,
    )


def choose_signature(ctx: Context, number: int):
    current = signature(ctx)
    if number:
        ticket = ctx.student.owned(number)
        if ticket.status != Status.DRAFT:
            raise Unavailable
        current = ticket.alias
    ctx.state_to(f"alias:{number}")
    ctx.say(
        f"В группе увидят · {current or 'Без имени'}\n\n"
        "Пришлите ФИО или псевдоним одним сообщением либо выберите вариант ниже.\n\n"
        "У подписанного вопроса модераторы могут открыть ваш профиль. Выбор сохранится для следующих вопросов.",
        [("Имя из Telegram", f"profile:{number}"), ("Без имени", f"reset:{number}")],
        [("‹ Назад", f"write:{number}" if number else "ask")],
    )


def set_signature(ctx: Context, number: int, name: str | None):
    if number:
        ctx.student.sign(number, ctx.profile if name is None else name)
    ctx.people.sign_as(ctx.user, name)
    if number:
        return draft(ctx, number)
    ctx.state_to("ask")
    ctx.say(
        f"От кого · {signature(ctx) or 'Без имени'}\n\nНапишите вопрос или прикрепите файл до 20 МБ.",
        [("Указать тему", "subjects"), ("Как подписать?", "alias")],
        [("‹ В меню", "home")],
    )
