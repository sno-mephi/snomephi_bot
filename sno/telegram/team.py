"""Private staff management. The database is authoritative even for old keyboards."""

import secrets
from urllib.parse import urlencode

from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    UsersShared,
)

from sno.application.access import Access, Member, Request, Role, Team
from sno.domain import AccessDenied, Unavailable
from sno.presentation import short, stamp
from sno.sqlite.roles import PAGE
from sno.telegram.context import HOME, Context, queue
from sno.telegram.dialogs import release_responder

LABELS = {
    Role.ADMIN: "Администратор",
    Role.EDITOR: "Редактор",
    Role.MODERATOR: "Модератор",
    Role.ANALYST: "Аналитик",
    Role.AUTHOR: "Автор",
}
DETAILS = {
    Role.ADMIN: "все разделы и управление младшими ролями",
    Role.EDITOR: "проверка постов, рассылки, планирование и статистика",
    Role.MODERATOR: "ответы, диалоги и история в группе",
    Role.ANALYST: "число подписчиков по темам",
    Role.AUTHOR: "подготовка черновиков для редакции",
}
BACK = [("‹ Команда", "team")]
ACTIONS = {
    "team",
    "member",
    "rolepick",
    "choose",
    "save",
    "revoke",
    "removeaccess",
    "audit",
    "links",
    "link",
    "requests",
    "request",
    "approve",
    "decline",
}


def labels(roles: Role):
    return ", ".join(label for role, label in LABELS.items() if roles & role) or "Пользователь"


def available(ctx: Context):
    return [role for role in LABELS if role != Role.ADMIN or ctx.access.allows(Role.OWNER)]


def pagination(action, page, entries):
    buttons = []
    if page:
        buttons.append(("‹ Назад", f"{action}:{page - 1}"))
    if len(entries) > PAGE:
        buttons.append(("Далее ›", f"{action}:{page + 1}"))
    return buttons


def directory(ctx: Context, page=0):
    ctx.state_to()
    members = ctx.directory.list(page)
    rows = []
    for member in members[:PAGE]:
        name = short(member.name, 24)
        rows.append([(f"{name} · {labels(member.roles)}", f"member:{member.person}")])
    ctx.say(
        "👥 Команда СНО\n\nВыберите сотрудника, чтобы изменить права. Владелец назначается в настройках.",
        [("➕ Выбрать в Telegram", "rolepick")],
        [("🔗 Пригласить по ссылке", "links")],
        [(f"Заявки · {ctx.directory.pending()}", "requests")] if ctx.access.allows(Role.OWNER) else [],
        *rows,
        pagination("team", page, members),
        [("Журнал изменений", "audit"), ("‹ Редакция", "admin")],
    )


def picker(ctx: Context):
    request = KeyboardButtonRequestUsers(
        request_id=secrets.randbelow(2**31 - 1) + 1,
        user_is_bot=False,
        max_quantity=1,
        request_name=True,
        request_username=True,
    )
    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Выбрать человека", request_users=request)],
            [KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    ctx.state_to(f"rolepick:{request.request_id}")
    ctx.say(
        {
            "text": "Нажмите «Выбрать человека» под полем ввода. Если его нет в списке, используйте приглашение по ссылке через /team.",
            "reply_markup": keyboard.model_dump(exclude_none=True),
        }
    )


def shared_user(ctx: Context, shared: UsersShared):
    ctx.access.require(Role.ADMIN)
    if not ctx.private or ctx.state != f"rolepick:{shared.request_id}" or len(shared.users) != 1:
        raise Unavailable
    user = shared.users[0]
    if user.user_id in (ctx.directory.owner, ctx.user):
        ctx.state_to()
        return ctx.say("Свои права и права владельца менять нельзя.", BACK)
    name = " ".join(x for x in (user.first_name, user.last_name) if x)
    if user.username:
        name += f" @{user.username}"
    if name:
        ctx.directory.identify(user.user_id, name)
    card(ctx, ctx.directory.member(user.user_id))


def consequences(current: Role, selected: Role):
    previous = Access(current)
    hints = []
    if previous.loses(Role.MODERATOR, selected):
        hints.append("Активные диалоги вернутся в очередь.")
    if previous.loses(Role.EDITOR, selected):
        hints.append("Отложенные посты вернутся в черновики.")
    if previous.loses(Role.AUTHOR, selected):
        hints.append("Посты снимутся с проверки.")
    return " ".join(hints)


def card(ctx: Context, member: Member, selected: Role | None = None):
    if selected is None:
        selected = member.roles
    header = f"{member.name}\nTelegram ID · {member.person}\nСейчас · {labels(member.roles)}"
    if member.person == ctx.user or member.roles & Role.ADMIN and not ctx.access.allows(Role.OWNER):
        ctx.state_to()
        return ctx.say(header + "\n\nМенять права этого сотрудника может только владелец.", BACK)
    nonce = secrets.randbits(42)
    ctx.state_to(f"roles:{member.person}:{member.version}:{int(selected)}:{nonce}")
    rows = []
    for role in available(ctx):
        mark = "✅" if selected & role else "▫️"
        rows.append([(f"{mark} {LABELS[role]}", f"choose:{nonce}:{int(role)}")])
    summary = "\n".join(f"{LABELS[r]} — {DETAILS[r]}" for r in available(ctx))
    if selected != member.roles and selected:
        if hint := consequences(member.roles, selected):
            summary += "\n\n" + hint
        rows.append([("Сохранить", f"save:{nonce}", "primary")])
    if member.roles:
        rows.append([("Снять все роли", f"revoke:{nonce}", "danger")])
    ctx.say(header + "\n\nМожно выбрать несколько ролей.\n" + summary, *rows, BACK)


def changed(ctx: Context, member: Member, selected: Role):
    if member.roles == selected:
        return
    if Access(member.roles).loses(Role.MODERATOR, selected):
        release_responder(ctx.conversations.store, ctx.outbox, ctx.team, member.person)
    if ctx.people.registered(member.person):
        queue(
            ctx.outbox,
            member.person,
            f"Ваши права в СНО изменились. Сейчас · {labels(selected)}.",
            [[("Открыть редакцию", "admin")]] if selected else [HOME],
        )


def selection(ctx: Context, action: str, nonce: int, value: int):
    mode, *parts = ctx.state.split(":")
    if (
        mode != ("revoke" if action == "removeaccess" else "roles")
        or len(parts) != 4
        or int(parts[-1]) != nonce
    ):
        raise Unavailable
    person, version, mask, _ = map(int, parts)
    selected = Role(mask)
    member = Team(ctx.directory, ctx.user, ctx.now).editable(person, selected)
    if member.version != version:
        return ctx.notice("Права уже изменились. Откройте карточку заново через /team.")
    if action == "choose":
        if Role(value) not in available(ctx):
            raise AccessDenied
        return card(ctx, member, selected ^ Role(value))
    if action == "revoke":
        ctx.state_to(f"revoke:{person}:{version}:0:{nonce}")
        return ctx.say(
            f"Снять все роли у {member.name} (ID {person})? " + consequences(member.roles, Role.USER),
            [("Снять роли", f"removeaccess:{nonce}", "danger"), ("Отмена", f"member:{person}")],
        )
    if action == "save" and not selected:
        raise Unavailable
    Team(ctx.directory, ctx.user, ctx.now).change(person, version, selected)
    changed(ctx, member, selected)
    ctx.notice("Права сохранены" if selected else "Роли сняты")
    directory(ctx)


def audit(ctx: Context, page: int):
    entries = ctx.directory.changes(page)
    lines = ["Журнал изменений · МСК"]
    for row in entries[:PAGE]:
        actor = ctx.directory.member(row["actor"])
        target = ctx.directory.member(row["person"])
        lines.append(
            f"{stamp(row['created'])} · {short(actor.name, 40)} ({actor.person})\n"
            f"{short(target.name, 40)} ({target.person})\n"
            f"{labels(Role(row['previous']))} → {labels(Role(row['current']))}"
        )
    if not entries:
        lines.append("Роли ещё не менялись.")
    ctx.say("\n\n".join(lines), pagination("audit", page, entries), BACK)


def link(ctx: Context, role: Role):
    token = Team(ctx.directory, ctx.user, ctx.now).invite(role)
    url = f"https://t.me/{ctx.username}?start=role_{token}"
    share = "https://t.me/share/url?" + urlencode({"url": url, "text": f"СНО · {LABELS[role]}"})
    ctx.say(
        f"🔗 {LABELS[role]} · {DETAILS[role]}\n\n{url}\n\nПосле запуска бота владелец получит заявку. Доступ появится после его подтверждения.",
        [("Поделиться", share)],
        [("‹ Выбрать другую роль", "links")],
        BACK,
    )


def request_body(ctx: Context, request: Request):
    member, role, number = request.member, request.role, request.number
    sender = ctx.directory.member(request.issuer)
    return (
        (
            f"Заявка на роль «{LABELS[role]}»\n{member.name}\nTelegram ID · {member.person}\n"
            f"Сейчас · {labels(member.roles)}\nПригласил · {sender.name} ({sender.person})"
        ),
        [("Одобрить", f"approve:{number}", "primary"), ("Отклонить", f"decline:{number}")],
    )


def join(ctx: Context, token: str):
    _, role = ctx.directory.invitation(token)
    if ctx.access.allows(role):
        ctx.state_to()
        return ctx.say("У вас уже есть эти права.", HOME)
    request = Team(ctx.directory, ctx.user, ctx.now).join(token, ctx.profile)
    ctx.state_to()
    if not request:
        return ctx.say("Ваша заявка уже ждёт решения владельца.", HOME)
    body, buttons = request_body(ctx, request)
    queue(ctx.outbox, ctx.directory.owner, body, [buttons])
    ctx.say(f"Заявка на роль «{LABELS[role]}» отправлена владельцу. Я сообщу о решении.", HOME)


def requests(ctx: Context, action: str, number: int):
    ctx.access.require(Role.OWNER)
    if action == "requests":
        ctx.state_to()
        entries = ctx.directory.requests(number)
        rows = []
        for item, person, _, role in entries[:PAGE]:
            name = short(ctx.directory.member(person).name, 30)
            rows.append([(f"{name} · {LABELS[Role(role)]}", f"request:{item}")])
        return ctx.say(
            "Заявки на доступ" if rows else "Нет ожидающих заявок.",
            *rows,
            pagination("requests", number, entries),
            BACK,
        )
    team = Team(ctx.directory, ctx.user, ctx.now)
    if action == "request":
        ctx.state_to()
        body, buttons = request_body(ctx, team.pending(number))
        return ctx.say(body, buttons, [("‹ Заявки", "requests")])
    approved = action == "approve"
    request = team.decide(number, approved)
    member, role = request.member, request.role
    if approved:
        changed(ctx, member, member.roles | role)
        result = "Роль выдана"
    else:
        queue(ctx.outbox, member.person, f"Заявка на роль «{LABELS[role]}» отклонена.")
        result = "Заявка отклонена"
    ctx.notice(result)
    if ctx.source:
        # A separate notification can arrive in the middle of a draft or dialog.
        current, _ = ctx.outbox.visible_screen(ctx.user)
        if current == ctx.source:
            return requests(ctx, "requests", 0)
        ctx.outbox.enqueue(
            ctx.chat,
            "editMessageText",
            {"message_id": ctx.source, "text": f"{result} · {member.name} · {LABELS[role]}"},
        )


def handle(ctx: Context, action: str, number: int, extra: int):
    ctx.access.require(Role.ADMIN)
    if action == "team":
        return directory(ctx, number)
    if action == "rolepick":
        return picker(ctx)
    if action == "member":
        member = ctx.directory.member(number)
        if not member.roles or number == ctx.directory.owner:
            raise AccessDenied
        return card(ctx, member)
    if action in ("choose", "save", "revoke", "removeaccess"):
        return selection(ctx, action, number, extra)
    if action in ("requests", "request", "approve", "decline"):
        return requests(ctx, action, number)
    ctx.state_to()
    if action == "audit":
        return audit(ctx, number)
    if action == "links":
        return ctx.say(
            "Какую роль предложить? Владелец подтверждает каждую заявку.",
            *[[(LABELS[role], f"link:{int(role)}")] for role in available(ctx)],
            BACK,
        )
    if action == "link":
        return link(ctx, Role(number))
    raise Unavailable
