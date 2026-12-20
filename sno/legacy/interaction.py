"""Private registration, questions, moderator deep links and the old reply keyboard."""

import datetime as dt
import re
import time

from sno.domain import Unavailable
from sno.legacy.alerts import CANCEL, Editor
from sno.legacy.catalog import EDITOR, SETTINGS, TAGS, TIMER, WEEK, draft
from sno.legacy.store import Collections
from sno.presentation import MOSCOW
from sno.sqlite.outbox import Outbox
from sno.sqlite.tickets import Tickets
from sno.telegram.api import keyboard
from sno.telegram.context import queue
from sno.telegram.formatting import labeled

HELP = """Это коммуникационный бот Студенческого научного общества НИЯУ МИФИ.

<b>Функционал</b>:
/start — перезагрузка бота
/help — вызов этой справки
Выбрать мероприятия, напоминания о которых вы хотели бы получать, можно в меню "Настройка рассылки"

Все текстовые сообщения и файлы видны модераторам."""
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
        self.admin = int(self.user.get("access_level", 0)) >= 1
        self.outbox = Outbox(self.db)
        self.tickets = Tickets(self.db)
        self.now = int(time.time())

    def say(self, text, *rows):
        queue(self.outbox, self.uid, text, rows)

    def home(self, text):
        labels = [WEEK, SETTINGS] + ([EDITOR] if self.admin else [])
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
        case = self.tickets.get(num)
        case.require_owner(uid)
        self.outbox.enqueue(
            self.team,
            "editMessageReplyMarkup",
            {
                "message_id": message,
                "reply_markup": keyboard(*self.card(uid, num, self.user.get("name") or "СНО")),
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
        doc = "document" in body
        card = {"document": body["document"], "caption": heading} if doc else heading
        if len(heading) > (1024 if doc else 4096):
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
        self.say(
            "Ваш вопрос отправлен и получен. Ожидайте ответа!"
            if doc
            else "Ваш вопрос отправлен, ожидайте ответа."
        )

    def contact(self, target, number):
        user = self.store.users.get(target)
        if not user or target <= 0:
            return self.say("Такого пользователя нет в системе!")
        if number:
            self.tickets.get(number).require_owner(target)
            message = self.outbox.card(self.team, number)
            if message:
                self.mark(target, number, message)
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

    def accepts_attachment(self, body: dict) -> bool:
        if "document" in body:
            return bool(self.user.get("name") or self.admin)
        state = (self.user.get("status") or [""])[0]
        return (
            "photo" in body
            and self.admin
            and state in ("alert_creator sending_photo", "salert_creators sending photo")
        )

    def message(self, body, file, message_id):
        text = body.get("text", "")
        cmd, _, args = text.partition(" ")
        cmd = cmd.split("@")[0]
        if cmd == "/start":
            if self.admin and (match := re.fullmatch(r"(\d{1,15})(?:_(\d{1,15}))?", args)):
                return self.contact(int(match[1]), int(match[2]) if match[2] else None)
            if "name" in self.user:
                return self.home("Вы уже зарегистрированы")
            self.store.ensure(self.uid)
            return self.say("Приветствуем! Введите ФИО для прохождения регистрации.")
        if not self.user:
            return self.say("Недостаточно прав!")
        if cmd == "/help":
            return self.home(HELP)
        if text == WEEK:
            week = self.store.users.get(-2, {}).get(
                "text", "<i>Список мероприятий пока не загружен в систему.</i>"
            )
            return self.home("<b>Мероприятия этой недели</b>\n\n" + week)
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
            if not self.admin:
                return self.say("Недостаточно прав!")
            if cmd == "/set_history":
                self.store.ensure(-2)["text"] = args.strip()
                return self.say("Готово!")
            return Editor(self.store, self.uid, message_id).start(cmd == "/new_salert" or text == TIMER)
        if match := re.fullmatch(r"/(reg|del)_(\d{1,15})", cmd):
            target = int(match[2])
            if self.uid != self.owner or target in (0, self.owner):
                return self.say("Недостаточно прав!")
            if match[1] == "reg":
                self.store.ensure(target)["access_level"] = 1
                return self.say("Администратор успешно добавлен в систему!")
            if target in self.store.users:
                self.store.users[target].pop("access_level", None)
            return self.say("Администратор успешно удален из системы!")
        if cmd == "/reload_data" and self.uid == self.owner:
            self.store.reload_users(self.owner)
            return self.say("Данные перезагружены!")
        if cmd in ("/save_data", "/reload_data", "/rerun", "/eval", "/asynceval"):
            if self.uid == self.owner and cmd == "/save_data":
                return self.say("Данные сохранены!")
            return self.say("Команда недоступна.")
        status = self.user.get("status")
        if self.admin and status and draft(self.user) is not None:
            return Editor(self.store, self.uid).input(text, body.get("photo"), body.get("uid"))
        if not text and "document" not in body:
            return self.say(
                "Забыли предупредить: бот поддерживает отправку только текстовых сообщений или вложений в виде файлов. "
            )
        if self.admin and status and status[0] == "writing_to":
            return self.preview(body, file)
        if "name" not in self.user:
            if not text or len(text) > 200:
                return self.say("Введите свое ФИО.")
            self.user["name"] = text
            return self.say(
                f"Проверьте правильность данных: {text}",
                [("Все верно", "reg_successful")],
                [("Изменить", "change_name")],
            )
        self.question(body, file)

    def callback(self, data, chat, source):
        if chat == self.team:
            if self.admin and (m := re.fullmatch(r"question_answered\?uid=(\d{1,15})", data)):
                ticket = self.outbox.ticket_for_reply(self.team, source)
                if ticket:
                    self.mark(int(m[1]), ticket, source)
            return
        if not self.user:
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
        if not self.admin:
            raise Unavailable
        if data == "reset_status":
            self.reset()
            self.outbox.enqueue(chat, "deleteMessage", {"message_id": source})
            return
        status = self.user.get("status")
        if status and status[0] == "writing_to":
            if data == "send_anonymously":
                return self.answer()
            if data == "edit_anonymously":
                status[2] = None
                self.say("Отправьте новый текст сообщения.", [CANCEL])
        elif status and draft(self.user) is not None:
            Editor(self.store, self.uid).action(data)
