"""Commit the inbox acknowledgement and the effects of each update together."""

import contextlib
import logging
import time
from contextlib import contextmanager

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import CallbackQuery, Message, Update, User

from sno.application.access import Access, Role
from sno.application.dialogs import Conversations, OwnQuestion
from sno.application.tickets import StudentTickets, TeamTickets
from sno.domain import AccessDenied, AlreadyAssigned, Unavailable
from sno.sqlite.audit import activity
from sno.sqlite.database import set_value, setting, transaction
from sno.sqlite.dialogs import Dialogs
from sno.sqlite.files import Attachments
from sno.sqlite.inbox import Inbox
from sno.sqlite.outbox import Outbox
from sno.sqlite.people import People
from sno.sqlite.publications import Publications
from sno.sqlite.roles import Directory
from sno.sqlite.tickets import Tickets
from sno.telegram.api import NETWORK_ERRORS
from sno.telegram.contacts import CONTACT_START, contact_case, lookup, show_author
from sno.telegram.content import TooLarge, content, download
from sno.telegram.context import DEAD, HOME, Context, denial, queue
from sno.telegram.dialogs import release_responder
from sno.telegram.limits import TelegramLimitError, validate
from sno.telegram.router import callback, private_message
from sno.telegram.team import shared_user
from sno.telegram.tickets import inbox, team_reply

logger = logging.getLogger(__name__)


class Receiver:
    def __init__(
        self,
        db,
        team: int,
        admins: set[int],
        username: str,
        owner: int | None = None,
        contact: str = "",
        *,
        legacy: bool = False,
    ):
        self.db = db
        self.team = team
        self.owner = owner or (next(iter(admins)) if len(admins) == 1 else 0)
        self.directory = Directory(db, self.owner)
        self.contact = contact.strip()[:100]
        self.username = username.lower()
        self.inbox = Inbox(db)
        self.outbox = Outbox(db)
        with transaction(db):
            self.directory.seed(admins)
            if not legacy:
                self.reconcile_dialogs()
        self.files = Attachments(db)
        self.dispatcher = Dispatcher(disable_fsm=True)
        router = Router(name="sno")
        router.callback_query.register(self.on_button)
        router.message.register(self.on_message, F.chat.type == "private")
        router.message.register(self.on_message, F.chat.id == team)
        self.dispatcher.include_router(router)

    def reconcile_dialogs(self):
        # Earlier builds allowed any group member to take a conversation.
        store = Dialogs(self.db)
        for person in store.responders() - self.directory.ids(Role.MODERATOR):
            release_responder(store, self.outbox, self.team, person)

    def remember_owner(self, actor: User):
        if actor.id == self.owner:
            set_value(self.db, f"owner_username_{self.owner}", actor.username or "")

    def owner_contact(self):
        username = setting(self.db, f"owner_username_{self.owner}", "")
        return self.contact or (f"@{username}" if username else f"tg://user?id={self.owner}")

    def acknowledge(self, update: Update):
        self.inbox.complete(update.update_id)

    async def receive(self, bot: Bot, update: Update):
        if not self.inbox.pending(update.update_id):
            return
        await self.dispatch(bot, update)
        if self.inbox.pending(update.update_id):
            # Unrelated groups and unsupported updates have no business effects.
            with transaction(self.db):
                self.acknowledge(update)

    async def dispatch(self, bot: Bot, update: Update):
        await self.dispatcher.feed_update(bot, update)

    @contextmanager
    def dialog(self, update: Update, actor: User, chat: int, *, after=0, source=None):
        now = int(time.time())
        user = actor.id
        profile = " ".join(actor.full_name.split())
        if actor.username:
            profile += f" @{actor.username}"
        tickets = Tickets(self.db)
        ctx = Context(
            user=user,
            chat=chat,
            team=self.team,
            access=Access(self.directory.member(user).roles),
            directory=self.directory,
            contact=self.owner_contact(),
            now=now,
            people=People(self.db),
            posts=Publications(self.db),
            inbox=self.inbox,
            outbox=self.outbox,
            student=StudentTickets(tickets, user, now),
            staff=TeamTickets(tickets, user, now),
            conversations=Conversations(Dialogs(self.db), tickets, user, now),
            update_id=update.update_id,
            username=self.username,
            profile=profile,
            after=after,
            source=source,
        )
        with transaction(self.db):
            self.remember_owner(actor)
            if ctx.access.roles:
                self.directory.identify(user, profile)
            if ctx.private:
                ctx.state = ctx.people.start(user, now)
                activity(self.db, now, user)
                if self.db.execute("DELETE FROM old_keyboards WHERE person=?", (user,)).rowcount:
                    queue(
                        self.outbox,
                        user,
                        {
                            "text": "Бот обновился. Кнопки диалога теперь под сообщением. Команды доступны через /menu.",
                            "reply_markup": {"remove_keyboard": True},
                        },
                    )
            original_state = ctx.state
            self.db.execute("SAVEPOINT action")
            try:
                yield ctx
            except TelegramLimitError as exc:
                self.db.execute("ROLLBACK TO action")
                ctx.notice(str(exc))
            except AccessDenied:
                self.db.execute("ROLLBACK TO action")
                if ctx.private and not source and original_state.startswith("live:"):
                    ctx.state_to()
                ctx.deny()
            except Unavailable:
                self.db.execute("ROLLBACK TO action")
                if ctx.private and not source and original_state.startswith("live:"):
                    ctx.state_to()
                ctx.notice("Это действие уже недоступно." if source else DEAD)
            except AlreadyAssigned:
                ctx.notice("Обращение уже взял другой участник команды.")
            except OwnQuestion:
                ctx.notice(
                    "Это ваш вопрос. Для диалога нужен второй аккаунт. Можно проверить обычный ответ в группе."
                )
            self.db.execute("RELEASE action")
            self.acknowledge(update)

    async def on_button(self, query: CallbackQuery, event_update: Update, bot: Bot):
        message = query.message
        if not query.data:
            return
        if not message or message.chat.id not in (query.from_user.id, self.team):
            with contextlib.suppress(*NETWORK_ERRORS):
                await bot.answer_callback_query(query.id, text=denial(self.owner_contact()), show_alert=True)
            return
        chat = message.chat.id
        with self.dialog(event_update, query.from_user, chat, source=message.message_id) as ctx:
            callback(ctx, query.data)
        try:
            await bot.answer_callback_query(query.id, text=ctx.toast, url=ctx.redirect, show_alert=ctx.alert)
        except NETWORK_ERRORS as exc:
            logger.warning("Callback acknowledgement failed: %s", type(exc).__name__)
            if ctx.redirect:
                argument = ctx.redirect.partition("?start=")[2]
                command = "/chat" if argument.startswith("talk_") else f"/start {argument}"
                with contextlib.suppress(*NETWORK_ERRORS):
                    await bot.answer_callback_query(
                        query.id, text=f"Откройте личный чат с ботом и отправьте {command}."
                    )

    async def on_message(self, message: Message, event_update: Update, bot: Bot):
        if not message.from_user or message.from_user.is_bot:
            return
        user, chat = message.from_user.id, message.chat.id
        ticket = None
        if chat == self.team:
            if (message.text or "").strip().lower() in ("/inbox", f"/inbox@{self.username}"):
                with self.dialog(event_update, message.from_user, chat) as ctx:
                    ctx.access.require(Role.MODERATOR)
                    inbox(ctx)
                return
            if not message.reply_to_message:
                return
            ticket = self.outbox.ticket_for_reply(chat, message.reply_to_message.message_id)
            if not ticket:
                return
            if not Access(self.directory.member(user).roles).allows(Role.MODERATOR):
                with self.dialog(event_update, message.from_user, chat) as ctx:
                    ctx.deny()
                return
        elif chat != user:
            return
        elif match := CONTACT_START.fullmatch((message.text or "").strip()):
            number = int(match[1])
            access = Access(self.directory.member(user).roles)
            profile = None
            with contextlib.suppress(AccessDenied, Unavailable):
                case = contact_case(Tickets(self.db), access, number)
                profile = await lookup(bot, case.person)
            with self.dialog(event_update, message.from_user, chat, after=message.message_id) as ctx:
                ctx.operation = "contact"
                show_author(ctx, number, profile)
            return
        elif message.users_shared:
            with self.dialog(event_update, message.from_user, chat, after=message.message_id) as ctx:
                shared_user(ctx, message.users_shared)
            return
        payload = content(message)
        if payload:
            try:
                validate(payload)
            except TelegramLimitError as exc:
                with self.dialog(event_update, message.from_user, chat, after=message.message_id) as ctx:
                    ctx.notice(str(exc))
                return
        data = None
        file = None
        issue = "Этот тип сообщения бот передать не может. Пришлите скриншот или опишите его текстом."
        if message.content_type in {"paid_media", "giveaway", "giveaway_winners", "invoice", "widget"}:
            issue = "Telegram не разрешает ботам копировать такие сообщения. Пришлите ссылку или скриншот."
        if payload and "uid" in payload:
            file = self.files.find(payload["uid"])
            if not file:
                try:
                    data = await download(bot, message)
                except (TooLarge, TelegramEntityTooLarge):
                    issue = "Файл больше 20 МБ. Пришлите ссылку или сжатую версию."
                except TelegramBadRequest as exc:
                    issue = (
                        "Файл больше 20 МБ. Пришлите ссылку или сжатую версию."
                        if "too big" in exc.message.lower()
                        else "Telegram не отдал файл. Пришлите его ещё раз."
                    )
                else:
                    issue = "Не удалось сохранить файл целиком. Пришлите его ещё раз."
                if data is None:
                    payload = None
        with self.dialog(event_update, message.from_user, chat, after=message.message_id) as ctx:
            if data and payload:
                file = self.files.save(payload["uid"], data)
            if not payload:
                if ctx.state.startswith("live:"):
                    ctx.say("Не отправлено. " + issue, [("К диалогу", "chats")])
                else:
                    ctx.say(issue, HOME if ctx.private else [])
            elif ctx.private:
                private_message(
                    ctx,
                    payload,
                    file,
                    bool(message.media_group_id),
                    message.reply_to_message.message_id if message.reply_to_message else None,
                )
            else:
                ctx.access.require(Role.MODERATOR)
                team_reply(ctx, ticket, payload, file, message.message_id)
            if data:
                self.files.discard_unused(file)
