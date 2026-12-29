import datetime as dt
import os

from sno.application.access import Role, describe_roles
from sno.application.publishing import Editorial
from sno.domain import TOPIC_LIMIT, AccessDenied, Post, Unavailable
from sno.legacy import bridge
from sno.presentation import MOSCOW, short, stamp
from sno.sqlite.database import set_value, setting
from sno.storage import measure
from sno.telegram.composer import Composition
from sno.telegram.context import (
    DEAD,
    HOME,
    Context,
    link_rows,
    publish_due,
    queue,
)
from sno.telegram.limits import validate
from sno.telegram.menus import topic_label, topics
from sno.telegram.scheduling import choose_time, confirm_post, enter_time, schedule_prompt, scheduled_list


def service(ctx: Context) -> Editorial:
    ctx.access.require(Role.AUTHOR)
    if not ctx.private:
        raise AccessDenied
    return Editorial(ctx.posts, ctx.user)


def admin_menu(ctx: Context):
    ctx.state_to()
    if not ctx.access.roles:
        raise AccessDenied
    rows = []
    roles = "Владелец" if ctx.access.allows(Role.OWNER) else describe_roles(ctx.access.roles)
    text = f"Управление СНО\nПрава · {roles}"
    if ctx.access.allows(Role.ADMIN):
        rows.append([("👥 Команда и права", "team")])
        text += dashboard(ctx)
    else:
        text += f"\n\nЗа доступом к управлению командой обратитесь к владельцу {ctx.contact}."
    if ctx.access.allows(Role.MODERATOR):
        rows.append([("💬 Диалоги", "chats"), ("Очередь", "inbox")])
    if ctx.access.allows(Role.AUTHOR):
        rows.append([("✍️ Создать пост", "newpost"), ("Публикации", "posts")])
        rows.append([("Мои черновики", "drafts")])
    if ctx.access.allows(Role.EDITOR):
        rows.append(
            [
                (f"🕒 Отложенные · {ctx.posts.scheduled_count(ctx.user)}", "scheduled"),
                (f"На проверке · {ctx.posts.review_count(ctx.user)}", "reviews"),
            ]
        )
    if ctx.access.allows(Role.ANALYST):
        rows.append([("📊 Статистика", "stats")])
    if ctx.access.allows(Role.ADMIN):
        rows.append([("Добавить тему", "addtopic")])
    if ctx.access.allows(Role.OWNER) and setting(ctx.people.db, "migration_time"):
        db = ctx.people.db
        if bridge.available(db, ctx.now):
            text += f"\n\nВозврат до {stamp(bridge.deadline(db))} МСК"
            mirror = int(setting(db, "mirror_time", "0"))
            text += "\nКопия JSON · " + (stamp(mirror) + " МСК" if mirror else "готовится")
            if mirror and ctx.now - mirror > bridge.INTERVAL * 3:
                text += " ⚠️ давно не обновлялась"
            rows.append([("Вернуться к старой версии", "rollback")])
        else:
            text += "\n\nСрок возврата истёк. Синхронизация остановлена."
    ctx.say(text, *rows, HOME)


def rollback(ctx: Context, action: str, nonce: int):
    ctx.access.require(Role.OWNER)
    if not ctx.private:
        raise AccessDenied
    db = ctx.people.db
    if not bridge.available(db, ctx.now):
        ctx.state_to()
        return ctx.notice("Срок возврата истёк. Работает новая версия.")
    if setting(db, "rollback_requested") == "1":
        return ctx.notice("Возврат уже запрошен.")
    if action == "rollback":
        ctx.state_to(f"rollback:{ctx.update_id}")
        return ctx.say(
            "Вернуться к старой версии для всех?\n\n"
            "Перед переключением создам резервную копию. Диалоги встанут на паузу. "
            "История, файлы и черновики сохранятся. Рассылки по расписанию продолжатся.\n\n"
            "В старой версии вопросы сразу уходят в беседу. Вернуться к новой можно через /migrate.",
            [("Подтвердить возврат", f"revert:{ctx.update_id}", "danger")],
            [("Отмена", "admin")],
        )
    if ctx.state != f"rollback:{nonce}":
        raise Unavailable
    ctx.state_to()
    set_value(db, "rollback_requested", 1)
    ctx.audit("rollback_request")
    ctx.say("Проверяю резервную копию и данные. Сообщу о результате.")


def dashboard(ctx: Context):
    count, open_count, failed, backup = ctx.people.dashboard()
    snapshot = int(backup or 0)
    last_backup = stamp(snapshot) + " МСК" if snapshot > 0 else "готовится"
    revision = os.getenv("SNO_VERSION", "")[:8]
    version = f"\nВерсия · {revision}" if revision else ""
    try:
        storage = measure(ctx.people.db)
        space = ("⚠️ " if storage.low(False) else "") + storage.description
    except OSError:
        space = "Не удалось проверить свободное место"
    failures = ctx.inbox.failures()
    incoming = f"Изолировано за 7 дней — {failures}\n" if failures else ""
    return (
        f"\n\nПользователей — {count}\nЖдут ответа — {open_count}\n"
        f"Ошибок доставки вне рассылок — {failed}\n"
        f"{incoming}Последний снимок — {last_backup}\n{space}{version}"
    )


def publication_label(post: Post) -> str:
    if post.status == "scheduled":
        when = (
            dt.datetime.fromtimestamp(post.due, MOSCOW).strftime("%d.%m %H:%M")
            if post.due
            else "Запланирован"
        )
        return f"📅 {when}"
    if post.status == "sent":
        return "✅ Опубликован"
    if post.review_id is not None:
        return "🟡 Проверка"
    return "✏️ Черновик"


def publication_list(ctx: Context, page: int = 0):
    posts = service(ctx).publications(page)
    rows = []
    for post in posts[:8]:
        title = topic_label(post, compact=True)
        if not post.topics:
            title = " ".join(Composition(post.payload).text.split()) or post.payload.get("name") or title
        label = f"{publication_label(post)} · №{post.id} {title}"
        action = f"post:{post.id}:{page}" if page else f"post:{post.id}"
        rows.append([(short(label, 41), action)])
    nav = []
    if page:
        nav.append(("‹ Назад", f"posts:{page - 1}"))
    if len(posts) > 8:
        nav.append(("Далее ›", f"posts:{page + 1}"))
    ctx.say(
        "Публикации · время московское" if posts else "Публикаций пока нет.",
        *rows,
        nav,
        [("✍️ Создать пост", "newpost", "success")],
        [("‹ Управление", "admin")],
    )


def draft_list(ctx: Context, page: int):
    drafts = service(ctx).drafts(page)
    ctx.state_to()
    rows = []
    for post in drafts[:8]:
        title = (
            " ".join(Composition(post.payload).text.split()) or post.payload.get("name") or topic_label(post)
        )
        rows.append([(f"№{post.id} · {title[:34]}", f"post:{post.id}")])
    nav = []
    if page:
        nav.append(("‹ Новее", f"drafts:{page - 1}"))
    if len(drafts) > 8:
        nav.append(("Старее ›", f"drafts:{page + 1}"))
    ctx.say(
        "Мои черновики постов" if drafts else "У вас пока нет черновиков постов.",
        *rows,
        nav,
        [("✍️ Создать пост", "newpost")],
        [("‹ Управление", "admin")],
    )


def editor(ctx: Context, num, page: int = 0):
    post = service(ctx).get(num)
    ctx.state_to(f"editing:{num}" if post.status == "draft" else "")
    view = [("Посмотреть пост", f"view:{num}")]
    back = [("‹ Публикации", f"posts:{page}" if page else "posts")]
    if revision := post.review_id:
        return ctx.say(
            f"🟡 Пост №{num} на проверке. Пока редактор его не взял, можно вернуть в черновики.",
            view,
            [("Вернуть в черновики", f"withdraw:{num}:{revision}")],
            back,
        )
    if post.status == "sent":
        counts = ctx.outbox.totals(num)
        published = f" · {stamp(post.published)} МСК" if post.published else ""
        return ctx.say(
            f"✅ Опубликован · №{num}{published}\n{topic_label(post)}\n\nПринято Telegram — {counts.get('done', 0)}\n"
            f"Ждут отправки — {counts.get('ready', 0)}\nОшибок — {counts.get('failed', 0)}\n"
            f"Отписались — {counts.get('skipped', 0)}",
            view,
            back,
        )
    if post.status == "scheduled":
        return ctx.say(
            f"📅 Запланирован · №{num}\n{topic_label(post)}\nОтправка {stamp(post.due)} МСК.\n\nЧтобы отменить отправку или изменить время, верните пост в черновики.",
            view,
            [("Вернуть в черновики", f"unschedule:{num}")],
            [("‹ Отложенные", "scheduled")],
            back,
        )
    audience = ctx.posts.audience_size(post.id)
    body = Composition(post.payload)
    excerpt = " ".join(body.text.split())[:110] or post.payload.get("name") or "Медиа без подписи"
    ctx.say(
        f"✏️ Черновик №{num} · {topic_label(post)}\nПолучателей — {audience}\n\n{excerpt}",
        *editor_controls(post, body, ctx.access.allows(Role.EDITOR)),
        back,
    )


def editor_controls(post: Post, body: Composition, can_publish: bool):
    number = post.id
    media = "Заменить файл" if body.media else "Добавить файл"
    if body.media and not body.captionable:
        yield [("Заменить сообщение", f"replace:{number}")]
    else:
        yield [("Изменить текст", f"text:{number}"), (media, f"media:{number}")]
    if body.media and body.text:
        yield [("Убрать файл", f"detach:{number}")]
    if body.movable_caption or not body.media:
        yield [(body.layout_label(), f"layout:{number}")]
    for position, link in enumerate(post.links, start=1):
        title = link.label
        yield [(f"✎ {title}", f"button:{number}:{position}"), ("Удалить", f"unlink:{number}:{position}")]
    if len(post.links) < 4:
        yield [("Добавить кнопку", f"button:{number}")]
    yield [("Предпросмотр", f"view:{number}"), ("Аудитория", f"topic:{number}")]
    if post.topics and not can_publish:
        yield [("Передать редактору", f"submitpost:{number}")]
    if post.topics and can_publish:
        yield [("Опубликовать", f"now:{number}"), ("🕒 Запланировать", f"when:{number}")]
    yield [("Удалить черновик", f"remove:{number}")]


def admin_action(ctx: Context, action, num, extra):
    if action == "admin":
        return admin_menu(ctx)
    if action in ("rollback", "revert"):
        return rollback(ctx, action, num)
    require_action(ctx, action)
    if action in ("reviews", "review", "accept", "returnpost"):
        return review_action(ctx, action, num, extra)
    if action == "scheduled":
        return scheduled_list(ctx, num)
    if action == "drafts":
        return draft_list(ctx, num)
    if action == "addtopic":
        ctx.state_to("addtopic")
        return ctx.say("Введите название новой темы до 32 символов.", [("Отменить", "admin")])
    if action == "posts":
        ctx.state_to()
        return publication_list(ctx, num)
    if action == "newpost":
        ctx.state_to("newpost")
        return ctx.say(
            "Пришлите или перешлите пост одним сообщением. Можно приложить файл до 20 МБ.",
            [("Отменить", "admin")],
        )
    return post_action(ctx, action, num, extra)


def post_action(ctx: Context, action: str, num: int, extra: int):
    editorial = service(ctx)
    if action == "post":
        return editor(ctx, num, extra)
    if action == "withdraw":
        editorial.withdraw(num, extra)
        return editor(ctx, num)
    if action == "unschedule":
        editorial.unschedule(num)
        ctx.audit("post_unschedule", num)
        return editor(ctx, num)
    if action == "view":
        return preview(ctx, editorial.get(num))
    post = editorial.draft(num)
    back = [("К черновику", f"post:{num}")]
    if action == "submitpost":
        post.confirmable()
        ctx.state_to(f"handoff:{num}:{ctx.update_id}")
        return ctx.say(
            "Передать пост на проверку? Когда редактор возьмёт его в работу, редактировать и публиковать сможет только он.",
            [("Передать", f"handoff:{num}:{ctx.update_id}")],
            back,
        )
    if action == "handoff":
        if ctx.state != f"handoff:{num}:{extra}":
            raise Unavailable
        editorial.submit(num, ctx.now)
        return editor(ctx, num)
    if action == "topic":
        return topics(ctx, num)
    if action == "now":
        return confirm_post(ctx, post)
    if action == "publish":
        return publish(ctx, num, extra)
    if action == "when":
        return schedule_prompt(ctx, num)
    if action == "quick":
        return choose_time(ctx, post, extra)
    if action in ("button", "text", "media", "replace"):
        return prompt(ctx, post, action, extra)
    if action == "remove":
        return ctx.say(f"Удалить черновик №{num}?", [("Удалить", f"delete:{num}")], back)
    if action == "delete":
        editorial.delete(num)
        ctx.state_to()
        return publication_list(ctx)
    if action == "aud":
        editorial.toggle_topic(num, extra)
        return topics(ctx, num, changed=extra)
    elif action == "clear":
        editorial.clear_links(num)
    elif action == "unlink":
        editorial.remove_link(num, extra)
    elif action == "layout":
        editorial.update_content(num, Composition(post.payload).toggle_layout())
    elif action == "detach":
        if not Composition(post.payload).text:
            raise Unavailable
        editorial.replace(num, Composition(post.payload).as_text(), None)
    else:
        raise Unavailable
    editor(ctx, num)


def preview(ctx: Context, post: Post):
    ctx.state_to(f"editing:{post.id}" if post.status == "draft" else "")
    ctx.say(post.payload, *link_rows(post), [("‹ Назад", f"post:{post.id}")])


def prompt(ctx: Context, post: Post, action: str, position: int):
    prompts = {
        "button": "Пришлите название и HTTPS-ссылку через |\nНапример, Программа | https://sno.mephi.ru/events",
        "replace": "Пришлите новую версию поста одним сообщением.",
        "text": "Отправьте новый текст. Форматирование Telegram сохранится.",
        "media": "Пришлите один файл до 20 МБ. Если в посте есть текст, он станет подписью.",
    }
    message = prompts[action]
    if action == "button" and position:
        if position > len(post.links):
            raise Unavailable
        link = post.links[position - 1]
        message += f"\n\nСейчас — {link.label} | {link.url}"
    ctx.state_to(f"{action}:{post.id}:{position}")
    ctx.say(message, [("Отменить", f"post:{post.id}")])


def publish(ctx: Context, num: int, due: int):
    if ctx.state != f"confirm:{num}:{due}":
        return ctx.say(DEAD, HOME)
    try:
        service(ctx).schedule(num, due, ctx.now)
    except ValueError:
        return schedule_prompt(ctx, num, "Выбранное время уже прошло. ")
    ctx.state_to()
    if due:
        validate(ctx.posts.get(num).payload)
        ctx.audit("post_schedule", num, detail=stamp(due) + " МСК")
        return ctx.say(
            f"🕒 Пост №{num} запланирован на {stamp(due)} МСК.",
            [("Открыть пост", f"post:{num}"), ("Отложенные", "scheduled")],
            [("‹ Управление", "admin")],
        )
    count = publish_due(ctx.posts, ctx.outbox, ctx.now, immediate_id=num, actor=ctx.user)
    ctx.say(
        f"Пост №{num} опубликован · получателей — {count}",
        [("Доставка", f"post:{num}"), ("К публикациям", "posts")],
        HOME,
    )


def admin_text(ctx: Context, action, num, payload, file, position=0):
    require_action(ctx, action)
    text = payload.get("text", "").strip()
    if action == "addtopic":
        if not 1 <= len(text) <= 32 or "\n" in text:
            return ctx.say("Нужна одна строка до 32 символов.", [("Отменить", "admin")])
        options = ctx.people.topics(ctx.user)
        if any(option["title"].strip().casefold() == text.casefold() for option in options):
            return ctx.say("Такая тема уже есть. Введите другое название.", [("Отменить", "admin")])
        if len(options) >= TOPIC_LIMIT:
            return ctx.say(f"Достигнут лимит в {TOPIC_LIMIT} тем.", [("‹ Управление", "admin")])
        ctx.people.add_topic(text)
        return admin_menu(ctx)
    if action == "newpost":
        number = service(ctx).create(payload, file)
        ctx.state_to()
        return topics(ctx, number)
    back = [("К черновику", f"post:{num}")]
    editorial = service(ctx)
    post = editorial.draft(num)
    if action == "when":
        return enter_time(ctx, post, text)
    body = Composition(post.payload)
    try:
        if action == "replace":
            editorial.replace(num, payload, file)
        elif action == "text":
            editorial.update_content(num, body.change_text(payload))
        elif action == "media":
            editorial.replace(num, body.change_media(payload), file)
        elif action == "button":
            label, _, url = text.partition("|")
            editorial.save_link(num, label.strip(), url.strip(), position)
    except ValueError as exc:
        if action == "button":
            return ctx.say(
                "Проверьте формат «Название | https://…». В посте может быть до четырёх ссылок.", back
            )
        return ctx.say(str(exc), back)
    return editor(ctx, num)


def require_action(ctx: Context, action: str):
    if action == "addtopic":
        ctx.access.require(Role.ADMIN)
    elif action in (
        "now",
        "when",
        "quick",
        "scheduled",
        "publish",
        "unschedule",
        "reviews",
        "review",
        "accept",
        "returnpost",
    ):
        ctx.access.require(Role.EDITOR)
    else:
        ctx.access.require(Role.AUTHOR)


def review_action(ctx: Context, action: str, num: int, revision: int = 0):
    editorial = service(ctx)
    ctx.state_to()
    if action == "reviews":
        posts = ctx.posts.reviews(ctx.user, num)
        rows = []
        for post in posts[:8]:
            name = ctx.directory.member(post.author).name
            rows.append(
                [
                    (
                        f"№{post.id} · {name[:25]} · {topic_label(post, compact=True)}",
                        f"review:{post.id}:{post.review_id}",
                    )
                ]
            )
        nav = []
        if num:
            nav.append(("‹ Назад", f"reviews:{num - 1}"))
        if len(posts) > 8:
            nav.append(("Далее ›", f"reviews:{num + 1}"))
        return ctx.say(
            "Посты на проверке" if posts else "Новых постов на проверке нет.",
            *rows,
            nav,
            [("‹ Управление", "admin")],
        )
    if action == "review":
        post = editorial.review(num, revision)
        return ctx.say(
            post.payload,
            *link_rows(post),
            [
                ("Взять в работу", f"accept:{num}:{revision}"),
                ("Вернуть автору", f"returnpost:{num}:{revision}"),
            ],
            [("‹ На проверке", "reviews")],
        )
    accepted = action == "accept"
    author = editorial.decide(num, revision, accepted)
    if accepted:
        queue(ctx.outbox, author, f"Редактор взял пост №{num} в работу.")
        return editor(ctx, num)
    queue(
        ctx.outbox,
        author,
        f"Редактор вернул пост №{num} на доработку.",
        [[("Открыть черновик", f"post:{num}")]],
    )
    ctx.notice("Пост возвращён автору")
    return review_action(ctx, "reviews", 0)
