"""One editor for the old immediate and timed notification formats."""

import time
from html import escape

from sno.domain import Link
from sno.legacy.catalog import TAGS, buttons, draft, payload, timestamp
from sno.legacy.store import Collections, insert
from sno.sqlite.outbox import Outbox
from sno.telegram.api import keyboard
from sno.telegram.context import queue

MAIN = "alert_creator main"
TIMED = "salert-creators main"
CANCEL = ("Отмена", "reset_status")


def broadcast(store: Collections, post: dict, tags=()) -> int:
    outbox = Outbox(store.db)
    body = payload(post)
    rows = [[button] for button in buttons(post)]
    count = 0
    for uid, person in store.users.items():
        if uid > 0 and (not tags or any(person.get(tag) for tag in tags)):
            queue(outbox, uid, body, rows)
            count += 1
    return count


def scheduled(store: Collections, now: int):
    ready = []
    for key, post in store.salerts.items():
        try:
            if timestamp(post["time"]) <= now:
                ready.append(key)
        except (ValueError, TypeError, KeyError):
            continue
    if ready:
        with store.change():
            for key in ready:
                post = store.salerts.pop(key)
                broadcast(store, post)


class Editor:
    def __init__(self, store: Collections, uid: int, after: int = 0):
        self.after = after
        self.store = store
        self.uid = uid
        self.user = store.users[uid]
        self.outbox = Outbox(store.db)

    def start(self, timed: bool):
        self.user.pop("alert_uid", None)
        if timed:
            self.user["salert"] = {"name": None, "time": None, "text": None, "photo": None, "buttons": []}
            self.user["status"] = ["salert_creators", 0]
        else:
            self.user["status"] = ["alert_creator", 0, None, [], None, []]
        self.main()

    @property
    def status(self):
        return self.user["status"]

    @property
    def timed(self):
        return len(self.status) == 2

    @property
    def prefix(self):
        return "salert_creators " if self.timed else "alert_creator "

    @property
    def back(self):
        return ("Назад", TIMED if self.timed else MAIN)

    @property
    def post(self):
        if self.timed:
            return self.user["salert"]
        return draft(self.user)

    def display(self, text, rows, photo=None):
        self.outbox.show(
            self.uid,
            {**payload({"text": text, "photo": photo}), "reply_markup": keyboard(*rows)},
            self.after,
            None,
        )

    def main(self):
        self.status[0] = self.prefix.strip()
        current = self.post
        text, photo = current.get("text"), current.get("photo")
        title = "рассылок по таймеру" if self.timed else "уведомлений"
        body = f"<b>Конструктор {title}</b>"
        rows = [[("Изменить фото" if photo else "Добавить фото", self.prefix + "change_photo")]]
        if photo:
            rows.append([("Удалить фото", self.prefix + "delete_photo")])
        noun = "рассылки" if self.timed else "уведомления"
        rows += [
            [(("Изменить" if text else "Добавить") + f" текст {noun}", self.prefix + "change_text")],
            [("Добавить кнопку", self.prefix + "add_button")],
        ]
        links = buttons(current)
        for i, (name, _) in enumerate(links):
            rows.append([(name or "Без названия", self.prefix + f"button_preview?id={i}")])
        valid = all(name and url for name, url in links)
        if text:
            body += "\n\nТекст уведомления:\n" + text
            if valid:
                rows.append([("Предпросмотр", self.prefix + "preview")])
        if self.timed:
            when = current.get("time")
            rows.append(
                [(f"Изменить таймер ({when})" if when else "Установить таймер", self.prefix + "change_time")]
            )
            if valid and (photo or text) and when and timestamp(when) > time.time():
                if name := current.get("name"):
                    body += "\n\nИмя отложенной задачи: " + escape(name)
                    rows.append([("Поставить в очередь! (нелья редачить)", "salert planning add")])
                else:
                    rows.append([("Установить имя задачи", "salerts set job name")])
        self.display(body + "\n\nВыберите дальнейшее действие:", rows + [[CANCEL]], photo)

    def prompt(self, state, text):
        self.status[0] = state
        self.display(text, [[self.back]])

    def button(self, i):
        self.status[0] = self.prefix.strip()
        name, url = buttons(self.post)[i]
        self.display(
            f"<b>Текст на кнопке</b>: {escape(name or 'не задан')}\n<b>Ссылка</b>: {escape(url or 'не задана')}",
            [
                [("Изменить текст на кнопке", self.prefix + f"name_button?id={i}")],
                [("Изменить ссылку", self.prefix + f"url_button?id={i}")],
                [("Удалить кнопку", self.prefix + f"delete_button?id={i}")],
                [self.back],
            ],
        )

    def audience(self):
        tags = self.status[5]
        rows = [[("Разослать!", self.prefix + "alert_final")]] if tags else []
        rows += [
            [(("✅" if tag in tags else "") + title, self.prefix + "toggle?tag=" + tag)]
            for tag, title in TAGS.items()
        ]
        self.display("Выберите тематики, соответствующие данному мероприятию:", rows + [[self.back]])

    def action(self, data: str):
        if data in (TIMED, MAIN):
            return self.main()
        if self.timed and data == "salerts set job name":
            return self.prompt("job waiting salert name", "Отправьте название задачи ответным сообщением.")
        if self.timed and data == "salert planning add":
            post = self.post
            if post.get("name") and post.get("time") and timestamp(post["time"]) > time.time():
                payload(post)
                for name, url in buttons(post):
                    Link(name, url)
                insert(self.store.salerts, self.user.pop("salert"))
                self.user.pop("status")
                self.display("Ваша задача успешно встала в очередь!", [])
            return
        if not data.startswith(self.prefix):
            return
        cmd, _, param = data.removeprefix(self.prefix).partition("?")
        if cmd == "change_text":
            return self.prompt(
                "salert_creators writing text" if self.timed else "alert_creator writing_text",
                "Отправьте текст уведомления ответным сообщением.",
            )
        if cmd == "change_time" and self.timed:
            return self.prompt(
                "salert sending time", 'Отправьте ответным сообщением время в формате "dd.mm.yyyy hh:mm"'
            )
        if cmd == "change_photo":
            return self.prompt(
                "salert_creators sending photo" if self.timed else "alert_creator sending_photo",
                "Отправьте фото ответным сообщением.",
            )
        if cmd == "delete_photo":
            self.user.pop("alert_uid", None)
            if self.timed:
                self.post.pop("photo_uid", None)
            return self.set_content("photo", None)
        links = self.post.get("buttons") if self.timed else self.status[3]
        if cmd == "add_button":
            links.append({"title": None, "link": None} if self.timed else {"name": None, "url": None})
            param = f"id={len(links) - 1}"
            cmd = "name_button"
        if param.startswith("id=") and param[3:].isdigit() and (i := int(param[3:])) < len(links):
            if cmd == "button_preview":
                return self.button(i)
            if cmd == "delete_button":
                links.pop(i)
                return self.main()
            if cmd == "name_button":
                state = "salert naming but" if self.timed else "alert_creator naming_button"
                return self.prompt(f"{state}?id={i}", "Отправьте текст на кнопке ответным сообщением.")
            if cmd == "url_button":
                state = "salert linking but" if self.timed else "alert_creator urling_button"
                return self.prompt(
                    f"{state}?id={i}",
                    "Отправьте ссылку, на которую должна вести кнопка, ответным сообщением.",
                )
        if cmd == "preview":
            post = self.post
            rows = [[b] for b in buttons(post)]
            if not self.timed:
                rows.append([("Разослать", self.prefix + "alert_stage1")])
            self.display(post["text"], rows + [[self.back]], post["photo"])
        if self.timed:
            return
        tags = self.status[5]
        if cmd == "toggle" and (tag := param.removeprefix("tag=")) in TAGS:
            if tag in tags:
                tags.remove(tag)
            else:
                tags.append(tag)
        if cmd in ("toggle", "alert_stage1"):
            return self.audience()
        if cmd == "alert_final" and tags and self.status[2]:
            post = self.post
            for name, url in buttons(post):
                Link(name, url)
            count = broadcast(self.store, post, tags)
            for tag in tags:
                row = next((x for x in self.store.postcoll.values() if x["tag"] == tag), None)
                if row is None:
                    row = {"tag": tag}
                    insert(self.store.postcoll, row)
                row.update(
                    text=post["text"],
                    keyboard=post["keyboard"],
                    photo=post["photo"],
                    photo_uid=post.get("photo_uid"),
                )
            self.user.pop("status")
            self.display(f"Уведомления поставлены в очередь ({count} получателей)!", [])

    def set_content(self, key, value):
        if self.timed:
            self.post[key] = value
        else:
            self.status[2 if key == "text" else 4] = value
        self.main()

    def input(self, text: str, photo: str | None, uid: str | None):
        state = self.status[0]
        if state in ("salert_creators sending photo", "alert_creator sending_photo") and photo:
            if self.timed:
                self.post["photo_uid"] = uid
            else:
                self.user["alert_uid"] = uid
            return self.set_content("photo", photo)
        if not text:
            return
        if state in ("salert_creators writing text", "alert_creator writing_text"):
            return self.set_content("text", text)
        if state == "salert sending time":
            try:
                if timestamp(text) <= time.time():
                    raise ValueError
            except ValueError:
                return self.prompt(state, 'Укажите будущее время по Москве в формате "dd.mm.yyyy hh:mm".')
            return self.set_content("time", text)
        if state == "job waiting salert name":
            return self.set_content("name", text.lower())
        if "?id=" in state:
            i = int(state.split("?id=")[1])
            row = (self.post["buttons"] if self.timed else self.status[3])[i]
            name, url = ("title", "link") if self.timed else ("name", "url")
            if "naming" in state:
                if len(text) > 42:
                    return self.prompt(state, "Введите до 42 символов.")
                row[name] = text
                if not row[url]:
                    return self.action(self.prefix + f"url_button?id={i}")
            else:
                try:
                    Link(row[name], text)
                except ValueError:
                    return self.prompt(state, "Отправьте ссылку https://")
                row[url] = text
            return self.button(i)
