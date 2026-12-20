import datetime as dt

from aiogram.utils.formatting import Bold

from sno.domain import Post
from sno.presentation import MOSCOW, stamp
from sno.telegram.context import HOME, Context, link_rows
from sno.telegram.formatting import formatted
from sno.telegram.signatures import signature


def menu(ctx: Context):
    ctx.state_to()
    dialog = ctx.conversations.active()
    name = signature(ctx) or "Без имени"
    uses_profile = ctx.people.alias(ctx.user) is None
    details = "Напишите вопрос прямо сюда. Перед отправкой его можно проверить."
    if dialog:
        details = f"Диалог №{dialog.ticket} на паузе."
    elif uses_profile:
        details += "\n\nМожно оставить имя из Telegram, указать ФИО или задать вопрос без имени."
    ctx.say(
        formatted(Bold("СНО НИЯУ МИФИ · тест"), "\n\n", details, "\n\nПодпись к вопросам · ", name),
        [("💬 Продолжить", f"resume:{dialog.ticket}", "primary"), ("Завершить", f"end:{dialog.ticket}")]
        if dialog
        else [],
        [("👤 Указать имя или ФИО" if uses_profile else "👤 Изменить имя", "name")],
        [("Задать вопрос", "ask"), ("Мои обращения", "mine")],
        [("Афиша недели", "week"), ("Новости", "feed")],
        [("Подписки", "subs"), ("О СНО", "about")],
        [("Редакция", "admin")] if ctx.access.roles else [],
    )


def topic_label(post: Post, *, compact=False) -> str:
    if not post.topics:
        return "Без темы"
    if compact and len(post.topics) > 1:
        return f"{post.topics[0].title} +{len(post.topics) - 1}"
    return ", ".join(topic.title for topic in post.topics)


def topics(ctx: Context, post=0, page=0, *, changed=None):
    options = ctx.people.topics(ctx.user)
    if post:
        draft = ctx.posts.get(post)
        draft.require_draft()
        ctx.state_to(f"editing:{post}")
        selected = {topic.id for topic in draft.topics}
    else:
        selected = {option["id"] for option in options if option["person"]}
    page_size = 5
    if changed:
        page = next(index for index, option in enumerate(options) if option["id"] == changed) // page_size
    pages = (len(options) + page_size - 1) // page_size
    page = min(page, pages - 1)
    rows = []
    for option in options[page * page_size : (page + 1) * page_size]:
        topic_id = option["id"]
        mark = "✓ " if topic_id in selected else "○ "
        action = f"aud:{post}:{topic_id}" if post else f"toggle:{topic_id}:{page}"
        rows.append([(mark + option["title"], action)])
    nav = []
    if page:
        nav.append(("‹ Назад", f"topics:{post}:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Ещё ›", f"topics:{post}:{page + 1}"))
    if post:
        button = "Готово" if selected else "К черновику"
        return ctx.say(
            f"Темы рассылки · {page + 1}/{pages}\n"
            f"Выбрано тем — {len(selected)} · получателей — {ctx.posts.audience_size(post)}\n"
            "Можно выбрать несколько. Каждый получит пост один раз.",
            *rows,
            nav,
            [(button, f"post:{post}")],
        )
    ctx.say(
        f"Подписки · {page + 1}/{pages}\n{len(selected)} из {len(options)} тем выбрано",
        *rows,
        nav,
        [("Отключить все", "mute")] if selected else [],
        HOME,
    )


def feed(ctx: Context, weekly):
    if weekly:
        monday = dt.datetime.fromtimestamp(ctx.now, MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0)
        monday -= dt.timedelta(days=monday.weekday())
        latest = ctx.posts.weekly(int(monday.timestamp()))
        if latest:
            ctx.say(latest.payload, *link_rows(latest), HOME)
        else:
            ctx.say(
                "На эту неделю афишу пока не опубликовали. Анонсы есть в канале СНО.",
                [("Канал СНО", "https://t.me/snomephi"), ("Мероприятия", "https://sno.mephi.ru/events")],
                [("Настроить подписки", "subs")],
                HOME,
            )
        return
    rows = []
    for row in ctx.posts.feed():
        rows.append(
            [(f"{stamp(row.published)[:5]} · {topic_label(row, compact=True)} №{row.id}", f"read:{row.id}")]
        )
    ctx.say(
        "Последние публикации" if rows else "Здесь появятся публикации команды СНО.",
        *rows,
        [("Канал СНО", "https://t.me/snomephi")],
        HOME,
    )


def about(ctx: Context):
    ctx.state_to()
    return ctx.say(
        "Студенческое научное общество НИЯУ МИФИ\nsno@mephi.ru",
        [("Вступить в команду", "https://sno.mephi.ru/#application_form")],
        [("Кружки", "https://sno.mephi.ru/kruzhok"), ("Проекты", "https://sno.mephi.ru/sciproject")],
        [("Конкурс «Признание»", "https://sno.mephi.ru/priznanie")],
        [("Канал СНО", "https://t.me/snomephi"), ("Задать вопрос", "ask")],
        HOME,
    )
