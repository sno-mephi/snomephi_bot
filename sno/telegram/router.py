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
from sno.telegram.menus import about, feed, menu, subscriptions, topics
from sno.telegram.signatures import (
    choose_signature,
    name_prompt,
    set_signature,
    signature,
)
from sno.telegram.tickets import (
    SUBJECTS,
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
    if action == "release":
        return dialogs.release(ctx, num, extra)
    if action == "begin":
        ctx.access.require(Role.MODERATOR)
        return dialogs.begin(ctx, num)
    if action == "resume":
        return dialogs.resume(ctx, num)
    if action == "end":
        return dialogs.confirm_end(ctx, num)
    if action == "finish":
        return dialogs.finish(ctx, num)
    if action == "home":
        return menu(ctx)
    if action == "name":
        return name_prompt(ctx)
    if action in ("usename", "hidename"):
        ctx.people.sign_as(ctx.user, None if action == "usename" else "")
        ctx.notice("Подпись сохранена")
        return menu(ctx)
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
    if dialog := ctx.conversations.active():
        return ctx.say(
            "Сейчас открыт диалог. Предпросмотр доступен в черновике.",
            [("К диалогу", f"resume:{dialog.ticket}")],
        )
    return menu(ctx)


def private_message(ctx: Context, payload, file, album=False, reply=None):
    text = payload.get("text", "").strip()
    if not ctx.state and text in (WEEK, SETTINGS, EDITOR, TIMER):
        return callback(ctx, {WEEK: "week", SETTINGS: "subs", EDITOR: "newpost", TIMER: "newpost"}[text])
    if text in (dialogs.END, dialogs.PAUSE, dialogs.CONTINUE) and ctx.conversations.active():
        if text == dialogs.END:
            return dialogs.confirm_end(ctx, 0)
        if text == dialogs.PAUSE:
            return dialogs.pause(ctx)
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
        ctx.access.require(Role.MODERATOR)
        return ctx.say("Откройте /inbox в группе СНО.", HOME)
    if command == "/chat":
        return dialogs.chat(ctx)
    if command == "/pause":
        return dialogs.pause(ctx)
    if command == "/end":
        return dialogs.confirm_end(ctx, 0)
    if command == "/preview":
        return preview_command(ctx)
    if command == "/cancel" and ctx.state.startswith("reportpick:"):
        return reports.picker_text(ctx, cancel=True)
    commands = {
        "/start": "home",
        "/help": "home",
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
        return ctx.say("Возврат отменён.", [("К редакции", "admin")])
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
            return menu(ctx)
        return set_signature(ctx, int(number or 0), text)
    if action == "live":
        if command.startswith("/"):
            return ctx.say("Команда не отправлена. /end — завершить диалог, /menu — на паузу.")
        if reply and ctx.outbox.ticket_for_reply(ctx.chat, reply) != int(number):
            return ctx.say(
                "Сообщение не отправлено. Ответьте на реплику из текущего диалога или напишите без цитаты."
            )
        return dialogs.relay(ctx, int(number), int(position), payload, file)
    if action == "held":
        return dialogs.hold(ctx, int(number), payload, file)
    if not action:
        active = ctx.conversations.active()
        if active:
            if reply and ctx.outbox.ticket_for_reply(ctx.chat, reply) == active.ticket:
                dialogs.enter(ctx, active)
                return dialogs.relay(ctx, active.ticket, ctx.now + 1800, payload, file)
            return dialogs.hold(ctx, active.ticket, payload, file)
        if reply and (ticket := ctx.outbox.ticket_for_reply(ctx.chat, reply)):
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
