from dataclasses import dataclass

from sno.application.access import Access
from sno.application.dialogs import Conversations
from sno.application.publishing import release_due
from sno.application.tickets import StudentTickets, TeamTickets
from sno.domain import Post
from sno.sqlite.audit import record
from sno.sqlite.inbox import Inbox
from sno.sqlite.outbox import Outbox
from sno.sqlite.people import People
from sno.sqlite.publications import Publications
from sno.sqlite.roles import Directory
from sno.telegram.api import keyboard, render
from sno.telegram.limits import validate

HOME = [("‹ В меню", "home")]
DEAD = "Эта кнопка уже неактуальна. Откройте /start."
FILE_HELP = "Пришлите текст, фото, видео, аудио или документ до 20 МБ. Для больших файлов подойдёт ссылка."


def denial(contact: str):
    return f"Недостаточно прав. Для доступа напишите главному администратору {contact}"


def message_body(payload, rows):
    if isinstance(payload, str):
        payload = {"text": payload, "link_preview_options": {"is_disabled": True}}
    _, params = render(payload)
    if rows:
        params["reply_markup"] = keyboard(*rows)
    validate(params)
    return params


def queue(outbox, chat, payload, rows=(), *, ticket=None, post=None, reply=None):
    if ticket and chat > 0:
        People(outbox.db).guard_other_dialog(chat, ticket)
    params = message_body(payload, rows)
    method, _ = render(params)
    if reply:
        params["reply_parameters"] = {"message_id": reply, "allow_sending_without_reply": True}
    outbox.enqueue(chat, method, params, ticket, post)


def link_rows(post: Post):
    return [[(link.label, link.url)] for link in post.links]


def publish_due(publications, outbox, now, *, immediate_id=None, scheduled_id=None, actor=None):
    recipients = 0
    for broadcast in release_due(publications, now, immediate_id or scheduled_id):
        post = broadcast.post
        method, params = render(message_body(post.payload, link_rows(post)))
        outbox.broadcast(broadcast.recipients, method, params, post.id)
        record(
            outbox.db, now, actor, "post_publish", post.id, detail=f"Получатели: {len(broadcast.recipients)}"
        )
        if immediate_id == post.id:
            recipients = len(broadcast.recipients)
            continue
        queue(
            outbox,
            post.author,
            f"Пост №{post.id} опубликован. В очереди рассылки — {len(broadcast.recipients)}. "
            "Результат можно посмотреть в разделе «Публикации».",
            [[("Публикации", "posts")]],
        )
    return recipients


@dataclass
class Context:
    user: int
    chat: int
    team: int
    access: Access
    directory: Directory
    contact: str
    now: int
    people: People
    posts: Publications
    inbox: Inbox
    outbox: Outbox
    student: StudentTickets
    staff: TeamTickets
    conversations: Conversations
    update_id: int
    username: str
    profile: str
    redirect: str | None = None
    state: str = ""
    after: int = 0
    source: int | None = None
    toast: str | None = None
    alert: bool = False
    operation: str = ""

    def audit(self, action: str, target: int | None = None, *, outcome: str = "ok", detail: str = ""):
        record(self.people.db, self.now, self.user, action, target, outcome=outcome, detail=detail)

    def deny(self):
        self.audit("access_denied", outcome="denied", detail=self.operation)
        text = denial(self.contact)
        if self.source:
            self.toast = text[:200]
            self.alert = True
        else:
            url = self.contact if self.contact.startswith(("https://", "tg://")) else ""
            if self.contact.startswith("@"):
                url = "https://t.me/" + self.contact[1:]
            self.say(text, [("Написать администратору", url)] if url else [], HOME if self.private else [])

    @property
    def private(self):
        return self.chat == self.user and self.user > 0

    def say(self, text, *rows, ticket=None, moderator_only=False):
        if self.private:
            self.outbox.show(
                self.chat, message_body(text, rows), self.after, self.source, moderator_only=moderator_only
            )
        else:
            queue(self.outbox, self.chat, text, rows, ticket=ticket)

    def notice(self, text):
        if self.source:
            self.toast = text[:200]
        else:
            self.say(text, HOME if self.private else [])

    def state_to(self, state=""):
        if self.state.startswith("held:") and not state.startswith("held:"):
            self.conversations.store.clear(int(self.state.split(":")[1]), self.user)
        self.state = state
        self.people.save_state(self.user, state)
