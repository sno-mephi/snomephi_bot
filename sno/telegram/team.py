"""Private staff management. The database is authoritative even for old keyboards."""

import secrets
from urllib.parse import urlencode

from aiogram.types import (
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    UsersShared,
)

from sno.application.access import OWNER_MANAGED, ROLE_LABELS, Access, Member, Request, Role, Team
from sno.application.access import describe_roles as labels
from sno.domain import AccessDenied, Unavailable
from sno.presentation import short, stamp
from sno.sqlite.roles import PAGE
from sno.telegram.context import HOME, Context, queue
from sno.telegram.dialogs import release_responder
from sno.telegram.screens import ROLE_GUIDE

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
    "pickrole",
    "makelink",
    "requests",
    "request",
    "approve",
    "decline",
}


def available(ctx: Context):
    return [role for role in ROLE_LABELS if not role & OWNER_MANAGED or ctx.access.allows(Role.OWNER)]


def role_buttons(ctx: Context, selected: Role, action: str, nonce: int):
    buttons = []
    for role in available(ctx):
        mark = "✅" if selected & role else "▫️"
        buttons.append((f"{mark} {ROLE_LABELS[role]}", f"{action}:{nonce}:{int(role)}"))
    rows = []
    if ctx.access.allows(Role.OWNER):
        rows.append([buttons.pop(0)])
    rows.extend(buttons[i : i + 2] for i in range(0, len(buttons), 2))
    return rows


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
        "👥 Команда и права\n\nВыберите сотрудника, чтобы изменить права. Назначать администраторов и аудиторов может только владелец.",
        [("➕ Добавить участника", "rolepick")],
        [("🔗 Пригласить по ссылке", "links")],
        [(f"Заявки · {ctx.directory.pending()}", "requests")] if ctx.access.allows(Role.OWNER) else [],
        *rows,
        pagination("team", page, members),
        [("Журнал изменений", "audit"), ("‹ Управление", "admin")],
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
    if member.person == ctx.user or member.roles & OWNER_MANAGED and not ctx.access.allows(Role.OWNER):
        ctx.state_to()
        return ctx.say(header + "\n\nМенять права этого сотрудника может только владелец.", BACK)
    nonce = secrets.randbits(42)
    ctx.state_to(f"roles:{member.person}:{member.version}:{int(selected)}:{nonce}")
    rows = role_buttons(ctx, selected, "choose", nonce)
    summary = "Отметьте одну или несколько ролей."
    if selected != member.roles and selected:
        summary = f"После сохранения · {labels(selected)}"
        if hint := consequences(member.roles, selected):
            summary += "\n" + hint
        rows.append([("Сохранить", f"save:{nonce}", "primary")])
    if member.roles:
        rows.append([("Снять все роли", f"revoke:{nonce}", "danger")])
    ctx.say({"photo": ROLE_GUIDE, "caption": header + "\n\n" + summary}, *rows, BACK)


def changed(ctx: Context, member: Member, selected: Role):
    if member.roles == selected:
        return
    if Access(member.roles).loses(Role.MODERATOR, selected):
        release_responder(ctx.conversations.store, ctx.outbox, ctx.team, member.person, actor=ctx.user)
    if ctx.people.registered(member.person):
        queue(
            ctx.outbox,
            member.person,
            f"Ваши права в СНО изменились. Сейчас · {labels(selected)}.",
            [[("Управление СНО", "admin")]] if selected else [HOME],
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


def invitation_picker(ctx: Context, selected: Role = Role.USER, nonce: int | None = None):
    if selected:
        Team(ctx.directory, ctx.user, ctx.now).require_inviter(selected)
    if nonce is None:
        nonce = secrets.randbits(42)
    ctx.state_to(f"invite:{nonce}:{int(selected)}")
    caption = "Выберите одну или несколько ролей для ссылки."
    rows = role_buttons(ctx, selected, "pickrole", nonce)
    if selected:
        caption = f"Выбрано · {labels(selected)}"
        rows.append([("🔗 Создать ссылку", f"makelink:{nonce}:{int(selected)}", "primary")])
    caption += "\nВладелец подтверждает каждую заявку целиком."
    ctx.say({"photo": ROLE_GUIDE, "caption": caption}, *rows, BACK)


def invitation_action(ctx: Context, action: str, nonce: int, value: int):
    mode, _, args = ctx.state.partition(":")
    if mode != "invite":
        raise Unavailable
    session, mask = map(int, args.split(":"))
    if nonce != session:
        raise Unavailable
    if action == "pickrole":
        if Role(value) not in available(ctx):
            raise AccessDenied
        return invitation_picker(ctx, Role(mask) ^ Role(value), nonce)
    if not mask or value != mask:
        raise Unavailable
    roles = Role(mask)
    token = Team(ctx.directory, ctx.user, ctx.now).invite(roles)
    ctx.audit("role_link", detail=labels(roles))
    ctx.state_to()
    url = f"https://t.me/{ctx.username}?start=role_{token}"
    share = "https://t.me/share/url?" + urlencode({"url": url, "text": f"СНО · {labels(roles)}"})
    ctx.say(
        f"🔗 {labels(roles)}\n\n{url}\n\nПосле перехода по ссылке и запуска бота владелец получит одну заявку на весь набор ролей.",
        [("Поделиться", share)],
        [("‹ Изменить роли", f"links:{mask}")],
        BACK,
    )


def request_body(ctx: Context, request: Request):
    member, role, number = request.member, request.role, request.number
    sender = ctx.directory.member(request.issuer)
    return (
        (
            f"Заявка на доступ · {labels(role)}\n{member.name}\nTelegram ID · {member.person}\n"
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
    ctx.audit("role_request", request.number, detail=labels(request.role))
    body, buttons = request_body(ctx, request)
    queue(ctx.outbox, ctx.directory.owner, body, [buttons])
    ctx.say(f"Заявка отправлена владельцу.\nРоли · {labels(role)}\nЯ сообщу о решении.", HOME)


def requests(ctx: Context, action: str, number: int):
    ctx.access.require(Role.OWNER)
    if action == "requests":
        ctx.state_to()
        entries = ctx.directory.requests(number)
        rows = []
        for item, person, _, role in entries[:PAGE]:
            name = short(ctx.directory.member(person).name, 30)
            rows.append([(f"{name} · {labels(Role(role))}", f"request:{item}")])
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
    ctx.audit(
        "role_approve" if approved else "role_decline", request.member.person, detail=labels(request.role)
    )
    member, role = request.member, request.role
    if approved:
        changed(ctx, member, member.roles | role)
        result = "Доступ выдан"
    else:
        queue(ctx.outbox, member.person, f"Заявка отклонена.\nРоли · {labels(role)}")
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
            {"message_id": ctx.source, "text": f"{result} · {member.name} · {labels(role)}"},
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
    if action in ("pickrole", "makelink"):
        return invitation_action(ctx, action, number, extra)
    if action in ("links", "link"):
        # Old single-role buttons open the new picker with that role selected.
        return invitation_picker(ctx, Role(number))
    if action == "audit":
        ctx.state_to()
        return audit(ctx, number)
    raise Unavailable
