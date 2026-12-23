import datetime as dt

from aiogram.utils.formatting import Bold

from sno.domain import Post
from sno.presentation import MOSCOW, stamp
from sno.telegram.context import HOME, Context, link_rows
from sno.telegram.formatting import formatted
from sno.telegram.signatures import signature

TOPICS_PER_PAGE = 10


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
        formatted(Bold("СНО НИЯУ МИФИ"), "\n\n", details, "\n\nПодпись к вопросам · ", name),
        [("💬 Продолжить", f"resume:{dialog.ticket}", "primary"), ("Завершить", f"end:{dialog.ticket}")]
        if dialog
        else [],
        [("👤 Указать имя или ФИО" if uses_profile else "👤 Изменить имя", "name")],
        [("💬 Задать вопрос", "ask"), ("Мои обращения", "mine")],
        [("📅 Афиша недели", "week"), ("Новости", "feed")],
        [("🔔 Подписки", "subs"), ("О СНО", "about")],
        [("✍️ Редакция", "admin")] if ctx.access.roles else [],
    )


def topic_label(post: Post, *, compact=False) -> str:
    if not post.topics:
        return "Без темы"
    if compact and len(post.topics) > 1:
        return f"{post.topics[0].title} +{len(post.topics) - 1}"
    return ", ".join(topic.title for topic in post.topics)


def topic_rows(options, selected, post, page):
    pair = []
    for option in options:
        topic_id, title = option["id"], option["title"]
        mark = "✓ " if topic_id in selected else ""
        action = f"aud:{post}:{topic_id}" if post else f"toggle:{topic_id}:{page}"
        button = (mark + title, action)
        if len(title) > 18:
            if pair:
                yield pair
                pair = []
            yield [button]
        else:
            pair.append(button)
            if len(pair) == 2:
                yield pair
                pair = []
    if pair:
        yield pair


def subscriptions(ctx: Context, action: str, num: int, page: int):
    if action == "mute":
        return topics(ctx, page=num, confirm=True)
    if action == "unsub":
        if ctx.state != f"mute:{num}:{page}":
            return ctx.notice("Выбор уже изменился. Откройте подписки заново.")
        for (topic,) in ctx.people.mute(ctx.user):
            ctx.audit("unsubscribe", topic)
        ctx.notice("Все подписки отключены")
    if action == "toggle":
        title, enabled = ctx.people.toggle(ctx.user, num)
        ctx.audit("subscribe" if enabled else "unsubscribe", num)
        ctx.notice(("Включено · " if enabled else "Отключено · ") + title)
    return topics(ctx, page=page)


def topics(ctx: Context, post=0, page=0, *, changed=None, confirm=False):
    options = ctx.people.topics(ctx.user)
    if post:
        draft = ctx.posts.get(post)
        draft.require_draft()
        ctx.state_to(f"editing:{post}")
        selected = {topic.id for topic in draft.topics}
    else:
        selected = {option["id"] for option in options if option["person"]}
    if changed:
        page = (
            next(index for index, option in enumerate(options) if option["id"] == changed) // TOPICS_PER_PAGE
        )
    pages = (len(options) + TOPICS_PER_PAGE - 1) // TOPICS_PER_PAGE
    page = min(page, pages - 1)
    start = page * TOPICS_PER_PAGE
    rows = topic_rows(options[start : start + TOPICS_PER_PAGE], selected, post, page)
    nav = []
    if page:
        nav.append(("‹ Назад", f"topics:{post}:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Далее ›", f"topics:{post}:{page + 1}"))
    if post:
        button = "Готово" if selected else "К черновику"
        return ctx.say(
            formatted(
                Bold(f"Темы рассылки · {page + 1}/{pages}"),
                f"\nВыбрано тем — {len(selected)} · получателей — {ctx.posts.audience_size(post)}\n"
                "Можно выбрать несколько. Каждый получит пост один раз.",
            ),
            *rows,
            nav,
            [(button, f"post:{post}")],
        )
    status = f"\nВыбрано {len(selected)} из {len(options)} · сохраняется сразу"
    controls = [("Отписаться от всех тем…", f"mute:{page}")] if selected else []
    if confirm and selected:
        ctx.state_to(f"mute:{ctx.update_id}:{page}")
        status += "\n\nОтменить все подписки, включая темы на других страницах?"
        controls = [("Да, отписаться", f"unsub:{ctx.update_id}:{page}"), ("Отмена", f"topics:0:{page}")]
    else:
        ctx.state_to()
    ctx.say(
        formatted(Bold(f"🔔 Подписки СНО · {page + 1}/{pages}"), status),
        *rows,
        nav,
        controls,
        [("← Главное меню", "home")],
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
