"""Private registration, questions, moderator deep links and the old reply keyboard."""

import datetime as dt
import re
import time
from html import escape

from sno.application.access import Access, Role, Team
from sno.domain import Unavailable
from sno.legacy.alerts import CANCEL, Editor
from sno.legacy.catalog import EDITOR, SETTINGS, TAGS, TIMER, TOPIC_NAMES, WEEK, draft
from sno.legacy.store import Collections
from sno.presentation import MOSCOW
from sno.sqlite.dialogs import Dialogs
from sno.sqlite.outbox import Outbox
from sno.sqlite.roles import LEGACY_STAFF, Directory
from sno.sqlite.tickets import Tickets
from sno.telegram.api import keyboard
from sno.telegram.context import queue
from sno.telegram.dialogs import release_responder
from sno.telegram.formatting import labeled
from sno.telegram.limits import visible

HELP = """Это коммуникационный бот Студенческого научного общества НИЯУ МИФИ.

<b>Функционал</b>:
/start — перезагрузка бота
/help — вызов этой справки
Выбрать мероприятия, напоминания о которых вы хотели бы получать, можно в меню "Настройка рассылки"

Текст и документы сразу уходят в СНО. Для фото, GIF и стикеров нажмите «Отправить».
Чтобы выйти из конструктора рассылки, используйте /start."""
QUESTION_MEDIA = {"photo", "animation", "sticker"}
PENDING_LIMIT = 10
DESCRIPTIONS = {
    "clubs": "Занятия студенческих кружков и клубов",
    "conference": "Конференции, постерные сессии",
    "olympiad": "Олимпиады и подготовка к ним",
    "education": "Школы, интенсивы, мастер-классы",
    "popsci": "Science Slam, фестивали, лектории",
    "tours": "Лаборатории и научно-исследовательские центры",
}


def preferences(user):
    lines = ["<b>Настройка уведомлений</b>", "Выберите интересующие вас направления:"]
    for tag, title in TAGS.items():
        state = "Включено" if user.get(tag) else "Выключено"
        detail = f"<i>{DESCRIPTIONS[tag]}</i>\n" if tag in DESCRIPTIONS else ""
        lines.append(f"<b>{title}</b>\n{detail}{state} - /toggle_{tag}")
    return "\n\n".join(lines)


class Interaction:
    def __init__(self, store: Collections, team: int, owner: int, username: str, uid: int):
        self.store = store
        self.db = store.db
        self.team = team
        self.owner = owner
        self.username = username
        self.uid = uid
        self.user = store.users.get(uid, {})
        self.directory = Directory(self.db, owner)
        access = (
            Access(self.directory.member(uid).roles)
            if store.returning
            else Access(LEGACY_STAFF if int(self.user.get("access_level", 0)) >= 1 else Role.USER)
        )
        self.editor = access.allows(Role.EDITOR)
        self.moderator = access.allows(Role.MODERATOR)
        self.outbox = Outbox(self.db)
        self.tickets = Tickets(self.db)
        self.now = int(time.time())

    def sync_profile(self):
        # The modern scheduler remains active. Apply legacy preferences in this same transaction.
        row = self.store.users.get(self.uid)
        if not row or not row.get("name"):
            return
        alias = None if row.get("_anonymous") else row["name"]
        self.db.execute(
            """INSERT INTO people(id,alias,created) VALUES(?,?,?)
            ON CONFLICT(id) DO UPDATE SET alias=coalesce(excluded.alias,people.alias),blocked=0""",
            (self.uid, alias, self.now),
        )
        for tag, title in TOPIC_NAMES.items():
            if tag not in row:
                continue
            if row[tag]:
                self.db.execute(
                    "INSERT OR IGNORE INTO subscriptions SELECT ?,id FROM topics WHERE title=?",
                    (self.uid, title),
                )
            else:
                self.db.execute(
                    "DELETE FROM subscriptions WHERE person=? AND topic=(SELECT id FROM topics WHERE title=?)",
                    (self.uid, title),
                )

    def change_access(self, target, grant):
        if self.store.returning:
            before = self.directory.member(target)
            roles = before.roles | LEGACY_STAFF if grant else Role.USER
            Team(self.directory, self.uid, self.now).change(target, before.version, roles)
            if Access(before.roles).loses(Role.MODERATOR, roles):
                release_responder(Dialogs(self.db), self.outbox, self.team, target)
        if grant:
            self.store.ensure(target)["access_level"] = 1
            return self.say("Администратор успешно добавлен в систему!")
        if target in self.store.users:
            self.store.users[target].pop("access_level", None)
            self.store.users[target].pop("_editor", None)
            self.store.users[target].pop("status", None)
            self.store.users[target].pop("_paused_alert", None)
        self.say("Администратор успешно удален из системы!")

    def say(self, text, *rows):
        queue(self.outbox, self.uid, text, rows)

    def home(self, text):
        labels = [WEEK, SETTINGS] + ([EDITOR] if self.editor else [])
        queue(
            self.outbox,
            self.uid,
            {
                "text": text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {
                    "keyboard": [[{"text": label}] for label in labels],
                    "resize_keyboard": True,
                },
            },
        )

    def card(self, uid, num, responder=None):
        mark = (
            (f"Ответил(-а): {responder}", "none")
            if responder
            else ("Ответил(-а)", f"question_answered?uid={uid}")
        )
        return [
            [mark],
            [("Связаться анонимно", f"https://t.me/{self.username}?start={uid}_{num}")],
            [("Связаться", f"tg://user?id={uid}")],
        ]

    def mark(self, uid, num, message):
        if num:
            self.tickets.get(num).require_owner(uid)
        elif uid not in self.store.users or uid <= 0:
            raise Unavailable
        # Older cards use the channel message ID in their link, before cases existed.
        self.outbox.enqueue(
            self.team,
            "editMessageReplyMarkup",
            {
                "message_id": message,
                "reply_markup": keyboard(*self.card(uid, num or message, self.user.get("name") or "СНО")),
            },
        )

    def question(self, body, file):
        # The original JSON only contains a counter. Preserve new questions and attachments from day one.
        counter = self.store.users[-1]
        previous = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='cases'").fetchone()
        number = max(int(counter["content"]), previous[0] if previous else 0) + 1
        counter["content"] = number
        alias = self.user["name"]
        self.db.execute("INSERT OR IGNORE INTO people(id,created) VALUES (?,?)", (self.uid, self.now))
        self.db.execute(
            """INSERT INTO cases(id,person,topic,alias,status,created,updated)
                          VALUES (?,?,'Другое',?,'open',?,?)""",
            (number, self.uid, alias, self.now, self.now),
        )
        self.tickets.add(number, self.uid, "student", body, file, self.now)
        self.tickets.submit(number, self.now)
        heading = f"#вопрос №{number}\nПользователь: {alias}"
        when = dt.datetime.fromtimestamp(self.now, MOSCOW).ctime()
        text = body.get("text") or body.get("caption")
        if text:
            heading += f"\nТекст обращения: {text}"
        heading += f"\n\nВремя обращения: {when}"
        if "text" in body and len(heading) <= 4096:
            card = heading
        elif "caption" in body and len(heading) <= 1024:
            card = {**body, "caption": heading, "caption_entities": []}
        else:
            card = None
        if card is None:
            queue(
                self.outbox,
                self.team,
                f"#вопрос №{number}\nПользователь: {alias}\nВремя обращения: {when}",
                self.card(self.uid, number),
                ticket=number,
            )
            queue(self.outbox, self.team, body, ticket=number)
        else:
            queue(self.outbox, self.team, card, self.card(self.uid, number), ticket=number)
        self.say(f"Вопрос №{number} принят. Ожидайте ответа.")

    def contact(self, target, number):
        user = self.store.users.get(target)
        if not user or target <= 0:
            return self.say("Такого пользователя нет в системе!")
        if number:
            try:
                case = self.tickets.get(number)
            except Unavailable:
                # The pre-upgrade link gives a recipient but no verifiable case or message.
                number = None
            else:
                case.require_owner(target)
                message = self.outbox.card(self.team, number)
                if message:
                    self.mark(target, number, message)
        self.reset()
        self.user["status"] = ["writing_to", str(target), None]
        self.user["reply_ticket"] = number
        self.say(
            f"Вы хотите написать анонимный ответ участнику {user.get('name', 'Без имени')}?\n\nЕсли это так, отправьте текст сообщения.\nЕсли нет, нажмите кнопку Отмена ниже.",
            [CANCEL],
        )

    def preview(self, body, file):
        status = self.user["status"]
        target = int(status[1])
        status[2] = body.get("text") or {"file_name": body.get("name"), "caption": body.get("caption")}
        self.user["reply_body"] = body
        self.user["reply_file"] = file
        title = f"Вы хотите написать участнику {self.store.users[target].get('name', 'Без имени')} сообщение:"
        text = body.get("text") or body.get("caption", "")
        preview = f"{title}\n{text}\n\nВерно?"
        rows = [
            [("Да, отправить", "send_anonymously")],
            [("Нет, отредактировать", "edit_anonymously")],
            [CANCEL],
        ]
        if len(preview) > (4096 if "text" in body else 1024):
            self.say(body)
            self.say(title + "\nВерно?", *rows)
        else:
            self.say(preview if "text" in body else {"document": body["document"], "caption": preview}, *rows)

    def reset(self):
        for key in ("status", "reply_ticket", "reply_body", "reply_file", "salert"):
            self.user.pop(key, None)

    def answer(self):
        status = self.user["status"]
        target = int(status[1])
        body = self.user.get("reply_body")
        if not body or not status[2] or target <= 0:
            raise Unavailable
        num = self.user.get("reply_ticket")
        if num:
            self.tickets.get(num).require_owner(target)
            item = self.tickets.add(num, self.uid, "team", body, self.user.get("reply_file"), self.now)
            self.tickets.confirm_reply(item, self.now)
            self.db.execute("UPDATE cases SET status='answered',updated=? WHERE id=?", (self.now, num))
        text = "text" in body
        heading = "Ответ на вопрос:" if text else "Сообщение от руководства СНО:"
        footer = (
            "Остались вопросы? Задайте их в ответном сообщении."
            if text
            else "Теперь вы можете написать ответное сообщение."
        )
        result = labeled(body, heading)
        key = "text" if text else "caption"
        if result and len(result[key]) + len(footer) + 2 <= (4096 if text else 1024):
            result[key] += "\n\n" + footer
            queue(self.outbox, target, result, ticket=num)
        else:
            queue(self.outbox, target, heading, ticket=num)
            queue(self.outbox, target, body, ticket=num)
        self.reset()
        self.say("Сообщение отправлено!")

    def editing(self):
        return self.editor and draft(self.user) is not None

    def accepts_attachment(self, body: dict) -> bool:
        state = (self.user.get("status") or [""])[0]
        if self.editing():
            return "photo" in body and state in (
                "alert_creator sending_photo",
                "salert_creators sending photo",
            )
        if state == "writing_to":
            return self.moderator and "document" in body
        return bool(self.user.get("name") and "document" in body)

    def offer_media(self, body, message_id):
        # Keep a bounded set of file references. Download only after confirmation.
        pending = self.user.setdefault("_question_media", {})
        pending[str(message_id)] = body
        if len(pending) > PENDING_LIMIT:
            del pending[min(pending, key=int)]
        queue(
            self.outbox,
            self.uid,
            "Отправить это вложение в СНО?",
            [[("Отправить", f"media:send:{message_id}"), ("Отмена", f"media:cancel:{message_id}")]],
            reply=message_id,
        )

    def pending_media(self, data):
        if not data.startswith("media:send:") or not self.user.get("name") or self.user.get("_resume"):
            return None
        if self.editing() or (self.user.get("status") or [""])[0] == "writing_to":
            return None
        return self.user.get("_question_media", {}).get(data.removeprefix("media:send:"))

    def confirm_media(self, data, source, file):
        pending = self.user.get("_question_media", {})
        key = data.rsplit(":", 1)[-1]
        if key not in pending:
            return self.say("Эта кнопка устарела. Пришлите вложение ещё раз.")
        if data.startswith("media:send:"):
            body = self.pending_media(data)
            if not body:
                return self.say("Вложение не отправлено. Откройте /start и пришлите его ещё раз.")
            if not file:
                return self.say("Не удалось сохранить вложение. Пришлите файл до 20 МБ.")
            self.question(body, file)
        del pending[key]
        if not pending:
            self.user.pop("_question_media")
        self.outbox.enqueue(self.uid, "deleteMessage", {"message_id": source})

    def message(self, body, file, message_id):
        text = body.get("text", "")
        cmd, _, args = text.partition(" ")
        cmd = cmd.split("@")[0]
        if cmd == "/rollback":
            return self.say("Сейчас работает старая версия. Откройте /start.")
        if cmd == "/start":
            self.user.pop("_question_media", None)
            if self.user.pop("_resume", False):
                return self.home(
                    "Включена старая версия. Следующие сообщения и документы сразу попадут в беседу СНО."
                )
            notice = Editor(self.store, self.uid).leave() if self.editing() else ""
            if self.moderator and (match := re.fullmatch(r"(\d{1,15})(?:_(\d{1,15}))?", args)):
                return self.contact(int(match[1]), int(match[2]) if match[2] else None)
            if "name" in self.user:
                if notice:
                    return self.home(
                        notice + "\n\nТеперь отправьте вопрос ещё раз. Текст и документы сразу попадут в СНО."
                    )
                return self.home("Вы уже зарегистрированы")
            self.store.ensure(self.uid)
            return self.say("Приветствуем! Введите ФИО для прохождения регистрации.")
        if not self.user:
            return self.say("Недостаточно прав!")
        if self.user.get("_resume"):
            return self.say("Сообщение не отправлено. Сейчас работает старая версия. Откройте /start.")
        if cmd == "/help":
            return self.home(HELP)
        if text == WEEK:
            week = self.store.users.get(-2, {}).get(
                "text", "<i>Список мероприятий пока не загружен в систему.</i>"
            )
            heading = "<b>Мероприятия этой недели</b>\n\n"
            return self.home(heading + week if len(visible(heading + week, "HTML")) <= 4096 else week)
        if text == SETTINGS:
            return self.home(preferences(self.user))
        if cmd.startswith("/toggle_"):
            tag = cmd[8:]
            if tag not in TAGS:
                return self.say("Команда не найдена")
            on = self.user[tag] = not self.user.get(tag, False)
            self.say(
                f'{"✅" if on else "❌"}Уведомления о мероприятиях "{TAGS[tag]}" {"включены" if on else "выключены"}.'
            )
            return
        if cmd == "/set_history" or cmd in ("/new_alert", "/new_salert") or text in (EDITOR, TIMER):
            if not self.editor:
                return self.say("Недостаточно прав!")
            if cmd == "/set_history":
                week = self.store.ensure(-2)
                week.pop("_modern_post", None)
                week["text"] = escape(args.strip())
                return self.say("Готово!")
            return Editor(self.store, self.uid, message_id).start(cmd == "/new_salert" or text == TIMER)
        if match := re.fullmatch(r"/(reg|del)_(\d{1,15})", cmd):
            target = int(match[2])
            if self.uid != self.owner or target in (0, self.owner):
                return self.say("Недостаточно прав!")
            return self.change_access(target, match[1] == "reg")
        if cmd == "/reload_data" and self.uid == self.owner and not self.store.returning:
            self.store.reload_users(self.owner)
            return self.say("Данные перезагружены!")
        if cmd in ("/save_data", "/reload_data", "/rerun", "/eval", "/asynceval"):
            if self.uid == self.owner and cmd == "/save_data":
                return self.say("Данные сохранены!")
            return self.say("Команда недоступна.")
        if text.strip().startswith("/") and self.store.returning:
            return self.say("Команда недоступна. Откройте /start.")
        status = self.user.get("status")
        if self.editing():
            return Editor(self.store, self.uid, message_id).input(text, body.get("photo"), body.get("uid"))
        if status and status[0] == "writing_to":
            if self.moderator:
                if not text and "document" not in body:
                    return self.say("Для ответа участнику отправьте текст или документ.", [CANCEL])
                return self.preview(body, file)
            self.reset()
            return self.say("Ответ не отправлен. Проверьте права через администратора.")
        if "name" not in self.user:
            if not text or len(text) > 200:
                return self.say("Введите свое ФИО.")
            self.user.pop("_anonymous", None)
            self.user["name"] = text
            self.user["_confirm_name"] = True
            return self.say(
                f"Проверьте правильность данных: {text}",
                [("Все верно", "reg_successful")],
                [("Изменить", "change_name")],
            )
        if "live_photo" not in body and QUESTION_MEDIA.intersection(body):
            return self.offer_media(body, message_id)
        if not text and "document" not in body:
            return self.say("Пришлите текст, документ, фото, GIF или стикер.")
        self.question(body, file)

    def callback(self, data, chat, source, file=None):
        if chat == self.team:
            if self.moderator and (m := re.fullmatch(r"question_answered\?uid=(\d{1,15})", data)):
                ticket = self.outbox.ticket_for_reply(self.team, source)
                self.mark(int(m[1]), ticket, source)
            return
        if not self.user or self.user.get("_resume"):
            raise Unavailable
        if re.fullmatch(r"media:(send|cancel):\d+", data):
            return self.confirm_media(data, source, file)
        if (
            self.store.returning
            and data in ("reg_successful", "change_name")
            and not self.user.pop("_confirm_name", False)
        ):
            raise Unavailable
        if data == "reg_successful" and self.user.get("name"):
            self.user.update({tag: True for tag in TAGS if tag != "clubs"})
            self.outbox.enqueue(chat, "deleteMessage", {"message_id": source})
            self.home("Регистрация прошла успешно. Задайте интересующий вопрос ответным сообщением.")
            return self.home(HELP)
        if data == "change_name":
            self.user.pop("name", None)
            self.outbox.enqueue(chat, "editMessageText", {"message_id": source, "text": "Введите свое ФИО."})
            return
        if not (self.editor or self.moderator):
            raise Unavailable
        if data == "reset_status":
            self.reset()
            self.outbox.enqueue(chat, "deleteMessage", {"message_id": source})
            return
        status = self.user.get("status")
        if self.moderator and status and status[0] == "writing_to":
            if data == "send_anonymously":
                return self.answer()
            if data == "edit_anonymously":
                status[2] = None
                self.say("Отправьте новый текст сообщения.", [CANCEL])
        elif self.editor and status and draft(self.user) is not None:
            if data == "leave_editor":
                self.outbox.enqueue(chat, "deleteMessage", {"message_id": source})
                return self.message({"text": "/start"}, None, source)
            Editor(self.store, self.uid).action(data)
