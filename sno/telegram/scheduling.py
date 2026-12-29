"""Telegram screens for one-off publication times and the editor's calendar."""

import datetime as dt

from aiogram.utils.formatting import Bold

from sno.domain import Post, Unavailable
from sno.presentation import MOSCOW, stamp
from sno.telegram.composer import Composition
from sno.telegram.context import Context
from sno.telegram.formatting import formatted
from sno.telegram.menus import topic_label


def scheduled_list(ctx: Context, page: int):
    ctx.state_to()
    posts = ctx.posts.scheduled(ctx.user, page)
    rows = []
    for post in posts[:8]:
        title = " ".join(Composition(post.payload).text.split()) or topic_label(post, compact=True)
        rows.append([(f"{stamp(post.due)} · {title[:24]}", f"post:{post.id}")])
    nav = []
    if page:
        nav.append(("‹ Раньше", f"scheduled:{page - 1}"))
    if len(posts) > 8:
        nav.append(("Позже ›", f"scheduled:{page + 1}"))
    ctx.say(
        formatted(
            Bold("🕒 Мои отложенные посты"),
            "\nВремя московское. Откройте пост, чтобы отменить отправку."
            if posts
            else "\nЗдесь пока пусто. В черновике выберите темы и нажмите «Запланировать».",
        ),
        *rows,
        nav,
        [("✍️ Создать пост", "newpost")],
        [("‹ Управление", "admin")],
    )


def schedule_options(now: int):
    tomorrow = dt.datetime.fromtimestamp(now, MOSCOW) + dt.timedelta(days=1)
    hour = now + 3600
    hour += -hour % 60  # Round up to the minute shown on the confirmation screen.
    options = {hour: f"Через час · {stamp(hour)[-5:]}"}
    for h in (10, 18):
        due = int(tomorrow.replace(hour=h, minute=0, second=0).timestamp())
        options[due] = f"Завтра в {h}:00"
    return options


def schedule_prompt(ctx: Context, num: int, hint=""):
    ctx.state_to(f"when:{num}:{ctx.now}")
    options = [(label, f"quick:{num}:{due}") for due, label in schedule_options(ctx.now).items()]
    ctx.say(
        formatted(
            Bold("🕒 Когда опубликовать пост?"),
            "\n",
            hint,
            f"Выберите время или пришлите дату и время по Москве.\nНапример, {stamp(ctx.now + 86400)}",
        ),
        options[:1],
        options[1:],
        [("К черновику", f"post:{num}")],
    )


def choose_time(ctx: Context, post: Post, due: int):
    num = post.id
    prefix = f"when:{num}:"
    if not ctx.state.startswith(prefix) or due not in schedule_options(int(ctx.state[len(prefix) :])):
        raise Unavailable
    if due <= ctx.now:
        return schedule_prompt(ctx, num, "Это время уже прошло. ")
    return confirm_post(ctx, post, due)


def enter_time(ctx: Context, post: Post, text: str):
    try:
        due = dt.datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=MOSCOW)
        if due.timestamp() <= ctx.now:
            raise ValueError
    except ValueError:
        return schedule_prompt(ctx, post.id, "Нужна будущая дата в формате ДД.ММ.ГГГГ ЧЧ:ММ. ")
    return confirm_post(ctx, post, int(due.timestamp()))


def confirm_post(ctx: Context, post: Post, due=0):
    num = post.id
    post.confirmable()
    ctx.state_to(f"confirm:{num}:{due}")
    label = f"{stamp(due)} МСК" if due else "сейчас"
    count = ctx.posts.audience_size(num)
    audience = (
        f"Получателей сейчас — {count}" if count else "Подписчиков пока нет. Пост появится в «Новостях»."
    )
    ctx.say(
        formatted(
            Bold(f"Опубликовать пост №{num} {label}?"),
            f"\nТемы · {topic_label(post)}\n{audience}\n\n{Composition(post.payload).text[:200]}",
        ),
        [
            ("Запланировать" if due else "Опубликовать", f"publish:{num}:{due}", "primary"),
            ("Назад", f"when:{num}" if due else f"post:{num}"),
        ],
    )
