import re

from sno.application.access import Role
from sno.application.commands import POST_DRAFT, QUESTION_DRAFT
from sno.domain import Unavailable
from sno.legacy.catalog import EDITOR, SETTINGS, TIMER, WEEK
from sno.telegram import dialogs, reports, team
from sno.telegram.context import HOME, Context, link_rows
from sno.telegram.drafts import change, draft, draft_action
from sno.telegram.editor import admin_action, admin_text, service
from sno.telegram.history import navigate
from sno.telegram.menus import about, account, feed, help_menu, menu, subscriptions, topics
from sno.telegram.signatures import (
    choose_signature,
    name_prompt,
    set_signature,
    signature,
)
from sno.telegram.tickets import (
    SUBJECTS,
    inbox,
    mine,
    show_case,
    submit,
    team_action,
)


def callback(ctx: Context, data):
    if not re.fullmatch(r"[a-z]+(?::[0-9]{1,16}){0,2}", data):
        return
    action, *args = data.split(":")
    ctx.operation = action
    num, extra = (list(map(int, args)) + [0, 0])[:2]
    if ctx.chat == ctx.team:
        ctx.access.require(Role.MODERATOR)
    if ctx.private and action in team.ACTIONS:
        return team.handle(ctx, action, num, extra)
    if ctx.private and ctx.state.startswith("live:") and action not in ("resume", "finish", "end"):
        ctx.state_to()
    if ctx.private and action in reports.ACTIONS:
        return reports.action(ctx, action, num, extra)
    if action in ("part", "entry", "thread", "page", "export"):
        return navigate(ctx, action, num, extra)
    if ctx.chat == ctx.team:
        return team_action(ctx, action, num)
    if not ctx.private:
        return
    if action == "inbox":
        return inbox(ctx, num)
    if action == "respond":
        ctx.access.require(Role.MODERATOR)
        ctx.conversations.invite(num)
        return dialogs.chat(ctx, num)
    if action in ("chats", "closing"):
        return dialogs.choices(ctx, num, closing=action == "closing")
    if action == "dialog":
        return dialogs.detail(ctx, num)
    if action == "undo":
        return dialogs.undo(ctx, num, extra)
    if action == "account":
        return account(ctx)
    if action == "release":
        return dialogs.release(ctx, num, extra)
    if action == "begin":
        ctx.access.require(Role.MODERATOR)
        return dialogs.begin(ctx, num)
    if action == "resume":
        return dialogs.resume(ctx, num)
    if action in ("end", "finish"):
        if not num:
            return dialogs.choices(ctx, closing=True)
        return dialogs.finish(ctx, num, extra)
    if action == "home":
        return menu(ctx)
    if action == "name":
        return name_prompt(ctx)
    if action in ("usename", "hidename"):
        ctx.people.sign_as(ctx.user, None if action == "usename" else "")
        ctx.notice("Подпись сохранена")
        return account(ctx)
    if action == "ask":
        ctx.state_to("ask")
        alias = signature(ctx) or "Без имени"
        return ctx.say(
            "Напишите вопрос или прикрепите файл до 20 МБ.\n"
            f"Перед отправкой вы сможете всё проверить.\n\nОт кого · {alias}",
            [("Указать тему", "subjects"), ("Как подписать?", "alias")],
            HOME,
        )
    if action == "subjects":
        return ctx.say(
            "Выберите тему обращения",
            *[[(title, f"subject:{i}")] for i, title in enumerate(SUBJECTS)],
            [("‹ Назад", "ask")],
        )
    if action == "subject" and num < len(SUBJECTS):
        ctx.state_to(f"ask:{num}")
        return ctx.say(
            f"{SUBJECTS[num]}\nНапишите вопрос или прикрепите файл до 20 МБ.",
            [("Изменить тему", "subjects")],
            HOME,
        )
    if action == "mine":
        ctx.state_to()
        return mine(ctx, num)
    if action == "case":
        return show_case(ctx, num)
    if action in ("write", "preview", "attach", "revise", "reword", "refile", "omit", "uncaption"):
        return draft_action(ctx, action, num, extra)
    if action == "send":
        return submit(ctx, num, extra)
    if action == "discard":
        ctx.student.discard(num)
        ctx.state_to()
        ctx.notice("Черновик отменён")
        return menu(ctx)
    if action == "alias":
        return choose_signature(ctx, num)
    if action in ("reset", "profile"):
        return set_signature(ctx, num, "" if action == "reset" else None)
    if action == "about":
        return about(ctx)
    if action in ("week", "feed"):
        ctx.state_to()
        return feed(ctx, action == "week")
    if action == "read":
        post = ctx.posts.get(num)
        if post.status != "sent":
            raise Unavailable
        return ctx.say(post.payload, *link_rows(post), [("‹ Новости", "feed"), ("В меню", "home")])
    if action == "topics":
        if num:
            service(ctx).draft(num)
        return topics(ctx, num, extra)
    if action in ("subs", "toggle", "mute", "unsub"):
        return subscriptions(ctx, action, num, extra)
    return admin_action(ctx, action, num, extra)


def preview_command(ctx: Context):
    mode, _, args = ctx.state.partition(":")
    number = int(args.partition(":")[0] or 0)
    if mode in QUESTION_DRAFT or (mode == "alias" and number):
        return draft(ctx, number)
    if mode in POST_DRAFT:
        return admin_action(ctx, "view", number, 0)
    if mode == "newpost":
        ctx.access.require(Role.AUTHOR)
    if mode in ("newpost", "append", "ask"):
        return ctx.say("Сначала пришлите текст или файл.", [("Отменить", "home")])
    if ctx.conversations.page():
        return ctx.say("Предпросмотр доступен в черновике.", [("К диалогам", "chats")], HOME)
    return menu(ctx)


def private_message(ctx: Context, payload, file, album=False, reply=None):
    text = payload.get("text", "").strip()
    if not ctx.state and text in (WEEK, SETTINGS, EDITOR, TIMER):
        return callback(ctx, {WEEK: "week", SETTINGS: "subs", EDITOR: "newpost", TIMER: "newpost"}[text])
    if text in (dialogs.END, dialogs.PAUSE, dialogs.CONTINUE) and (
        not ctx.state or ctx.state.startswith(("live:", "held:"))
    ):
        if text == dialogs.END:
            return dialogs.end_current(ctx)
        if text == dialogs.PAUSE:
            return menu(ctx)
        return dialogs.chat(ctx)
    command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
    if command == "/start" and (match := re.fullmatch(r"/start(?:@\w+)? role_([A-Za-z0-9_-]{24})", text)):
        ctx.operation = "role_join"
        return team.join(ctx, match[1])
    if command == "/start" and (match := re.fullmatch(r"/start(?:@\w+)? talk_([0-9]{1,14})", text)):
        ctx.access.require(Role.MODERATOR)
        return dialogs.chat(ctx, int(match[1]))
    if command == "/start" and (match := re.fullmatch(r"/start(?:@\w+)? history_([0-9]{1,16})", text)):
        return callback(ctx, f"thread:{match[1]}")
    if command == "/start" and (match := re.fullmatch(r"/start(?:@\w+)? (\d{1,15})_(\d{1,15})", text)):
        ctx.access.require(Role.MODERATOR)
        target, number = map(int, match.groups())
        ctx.staff.store.get(number).require_owner(target)
        ctx.conversations.invite(number)
        return dialogs.chat(ctx, number)
    if command == "/inbox":
        return inbox(ctx)
    if command == "/help":
        return help_menu(ctx)
    if command == "/start":
        return menu(ctx, welcome=True)
    if command == "/chat":
        return dialogs.chat(ctx)
    if command == "/pause":
        return menu(ctx)
    if command == "/end":
        return dialogs.end_current(ctx)
    if command == "/preview":
        return preview_command(ctx)
    if command == "/cancel" and ctx.state.startswith("reportpick:"):
        return reports.picker_text(ctx, cancel=True)
    commands = {
        "/cancel": "home",
        "/menu": "home",
        "/ask": "ask",
        "/my": "mine",
        "/name": "name",
        "/week": "week",
        "/news": "feed",
        "/subscriptions": "subs",
        "/team": "team",
        "/admin": "admin",
        "/rollback": "rollback",
        "/post": "newpost",
        "/drafts": "drafts",
        "/stats": "stats",
    }
    if command in commands:
        return callback(ctx, commands[command])
    if command.startswith("/") and not ctx.state:
        return menu(ctx)
    action, _, arguments = ctx.state.partition(":")
    number, _, position = arguments.partition(":")
    if action == "reportdate":
        ctx.operation = "reportdate"
        return reports.dates(ctx, int(number), int(position), text)
    if action == "reportpick":
        ctx.operation = action
        return reports.picker_text(ctx)
    if action == "rollback":
        ctx.state_to()
        return ctx.say("Возврат отменён.", [("К управлению", "admin")])
    if action == "mute":
        return topics(ctx, page=int(position))
    if action in ("rolepick", "roles", "revoke", "invite"):
        ctx.access.require(Role.ADMIN)
        if text == "Отмена":
            return team.directory(ctx)
        return ctx.say("Для управления доступом используйте кнопки.", team.BACK)
    if action in ("alias", "name"):
        if not 1 <= len(text) <= 100 or "\n" in text:
            return ctx.say(
                "Введите имя одной строкой до 100 символов.",
                [("‹ Назад", "name" if action == "name" else f"alias:{number or 0}")],
            )
        if action == "name":
            ctx.people.sign_as(ctx.user, text)
            return account(ctx)
        return set_signature(ctx, int(number or 0), text)
    if action in ("live", "held"):
        if command.startswith("/"):
            return ctx.say("Команда не отправлена. /end — закрыть обращение, /menu — выйти в меню.")
        if reply and ctx.outbox.ticket_for_reply(ctx.chat, reply) != int(number):
            return ctx.say(
                f"Не отправлено. Сейчас выбран диалог №{number}. Выберите нужное обращение.",
                [("Выбрать диалог", "chats")],
                HOME,
            )
        if action == "held":
            return dialogs.hold(ctx, int(number), payload, file)
        return dialogs.relay(ctx, int(number), int(position), payload, file)
    if not action and reply and (ticket := ctx.outbox.ticket_for_reply(ctx.chat, reply)):
        if ctx.conversations.for_ticket(ticket):
            return dialogs.hold(ctx, ticket, payload, file)
        return draft(ctx, ticket, payload, file)
    if action in ("reword", "refile"):
        return change(ctx, action, int(number), int(position), payload, file, album)
    if action in ("addtopic", "newpost", "replace", "button", "when", "text", "media"):
        if album:
            return ctx.say("Для поста выберите один файл с подписью. Альбомы пока не поддерживаются.", HOME)
        return admin_text(ctx, action, int(number or 0), payload, file, int(position or 0))
    if action == "confirm":
        ctx.access.require(Role.EDITOR)
        return ctx.say("Сначала подтвердите публикацию или вернитесь к черновику.", [("Публикации", "posts")])
    if action in ("editing", "handoff"):
        ctx.access.require(Role.AUTHOR)
        return ctx.say("Чтобы исправить пост, откройте его редактор.", [("К черновику", f"post:{number}")])
    if action in ("write", "append"):
        return draft(ctx, int(number), payload, file)
    topic = SUBJECTS[int(number)] if action == "ask" and number else SUBJECTS[-1]
    draft(ctx, ctx.student.begin(topic, signature(ctx)), payload, file)
