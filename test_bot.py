import asyncio
import datetime as dt
import io
import itertools
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import GetChat, SendMessage
from aiogram.types import BufferedInputFile, ChatFullInfo, Message, Update

from sno.application.access import Role
from sno.application.reporting import Period
from sno.domain import Link
from sno.legacy import bridge
from sno.legacy.alerts import scheduled
from sno.legacy.migration import prepare
from sno.legacy.runtime import VersionedReceiver
from sno.legacy.store import migrated
from sno.presentation import MOSCOW, stamp
from sno.sqlite.commands import CommandScopes
from sno.sqlite.database import (
    backup,
    connect,
    initialize,
    restore,
    setting,
    transaction,
)
from sno.sqlite.outbox import Outbox
from sno.sqlite.publications import Publications
from sno.storage import GIB, Storage, measure
from sno.telegram.api import keyboard
from sno.telegram.commands import CommandMenus
from sno.telegram.context import publish_due
from sno.telegram.delivery import deliver, now, scheduler, sender
from sno.telegram.incoming import FetchUpdates, Incoming, chat_id
from sno.telegram.limits import TelegramLimitError, Traffic, validate
from sno.telegram.storage import check_storage
from sno.telegram.updates import Receiver

TEAM = -123
ADMIN = 22
STUDENT = 11
DOC = {
    "document": {"file_id": "file1", "file_unique_id": "uid1", "file_name": "project.pdf"},
    "caption": "Моя работа",
}


class FakeTelegram(Bot):
    def __init__(self):
        super().__init__("999:offline")
        self.sent = []
        self.documents = []
        self.failure = None
        self.counter = 200

    async def __call__(self, method, request_timeout=None):
        if self.failure:
            raise self.failure
        name = method.__api_method__
        if name == "sendDocument" and isinstance(method.document, BufferedInputFile):
            data = method.document.data
            self.documents.append(
                (method.chat_id, method.document.filename, data if data.startswith(b"PK") else data.decode())
            )
        params = method.model_dump(exclude_none=True, exclude_defaults=True)
        if name in ("setMyCommands", "deleteMyCommands"):
            self.sent.append((name, method.model_dump(exclude_none=True)))
            return True
        self.sent.append((name, params))
        if name in ("deleteMessage", "answerCallbackQuery"):
            return True
        self.counter += 1
        return Message.model_validate(
            {
                "message_id": params.get("message_id", self.counter),
                "date": 1,
                "chat": {"id": params["chat_id"], "type": "private"},
            }
        )

    async def get_file(self, file_id, **kwargs):
        from aiogram.types import File

        return File(file_id=file_id, file_unique_id="fixture", file_path="fixture")

    async def download_file(self, file_path, destination, **kwargs):
        destination.write(b"pdf fixture")

    def calls(self, name):
        return [params for method, params in self.sent if method == name]


class Flow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = connect(self.directory / "sno.sqlite")
        self.addCleanup(self.db.close)
        initialize(self.db, 999, TEAM)
        self.api = FakeTelegram()
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        self.menus = CommandMenus(CommandScopes(self.db), TEAM, {ADMIN})
        self.seq = 0

    def one(self, sql, *params):
        return self.db.execute(sql, params).fetchone()

    def existing_users_without_subscriptions(self, *users):
        self.db.executemany(
            "INSERT INTO people(id,created,alias) VALUES (?,?,NULL)", ((user, now()) for user in users)
        )

    def raw_update(self, content, user=STUDENT, chat=None, ref=None, source=None):
        self.seq += 1
        actor = {
            "id": user,
            "first_name": "Demo",
            "last_name": "Example",
            "username": "demo_user",
            "is_bot": False,
        }
        message = {
            "message_id": source or self.seq,
            "date": 1,
            "from": actor,
            "chat": {"id": chat or user, "type": "supergroup" if chat else "private"},
        }
        if ref:
            message["reply_to_message"] = {"message_id": ref, "date": 1, "chat": message["chat"]}
        update = {"update_id": self.seq}
        if isinstance(content, str) and content.startswith(":"):
            update["callback_query"] = {
                "data": content[1:],
                "chat_instance": "test",
                "message": message,
                "from": actor,
                "id": str(self.seq),
            }
        else:
            message.update({"text": content} if isinstance(content, str) else content)
            update["message"] = message
        return update

    async def update(self, content, user=STUDENT, chat=None, ref=None, source=None):
        update = self.raw_update(content, user, chat, ref, source)
        self.receiver.inbox.store([(chat_id(update), update)], now())
        parsed = Update.model_validate(update, context={"bot": self.api})
        await self.receiver.receive(self.api, parsed)
        return parsed

    def screen(self, user=STUDENT):
        row = self.one("SELECT payload FROM queue WHERE chat=? AND method='screen' ORDER BY id DESC", user)
        return json.loads(row[0])["body"]

    def button(self, prefix, user=STUDENT):
        for row in self.screen(user)["reply_markup"]["inline_keyboard"]:
            for button in row:
                if button.get("callback_data", "").startswith(prefix):
                    return ":" + button["callback_data"]
        self.fail(f"No button {prefix}")

    def button_named(self, title, user=STUDENT):
        for row in self.screen(user)["reply_markup"]["inline_keyboard"]:
            for button in row:
                if button["text"] == title:
                    return ":" + button["callback_data"]
        self.fail(f"No button {title}")

    async def flush(self):
        for job in self.db.execute("SELECT * FROM queue WHERE status='ready' ORDER BY id").fetchall():
            await deliver(self.db, self.api, job, TEAM, owner=self.receiver.owner)

    async def test_poll_accepts_batch_before_validation_and_quarantines_only_bad_message(self):
        self.existing_users_without_subscriptions(STUDENT, 33)
        worker = Incoming(self.receiver)
        bad = self.raw_update("Закрытый текст")
        del bad["message"]["message_id"]
        private = self.raw_update(":toggle:2")
        other = self.raw_update(":toggle:3", 33)
        stop = asyncio.Event()

        async def fetch(request, request_timeout):
            self.assertIsInstance(request, FetchUpdates)
            self.assertEqual(request.offset, 0)
            stop.set()
            body = json.dumps({"ok": True, "result": [bad, private, other]})
            return self.api.session.check_response(self.api, request, 200, body).result

        await worker.poll(fetch, stop)
        self.assertEqual(self.receiver.inbox.offset(now()), 4)
        self.assertEqual(self.one("SELECT count(*) FROM incoming")[0], 3)
        await worker.step(self.api)
        await worker.step(self.api)
        self.assertEqual(tuple(self.one("SELECT * FROM subscriptions")), (33, 3))
        self.assertFalse(await worker.step(self.api))
        for attempt in (2, 3, 4):
            due = self.one("SELECT due FROM incoming WHERE update_id=1")[0]
            with patch("sno.telegram.incoming.time.time", return_value=due):
                self.assertTrue(await worker.step(self.api))
                self.assertEqual(self.one("SELECT attempts FROM incoming WHERE update_id=1")[0], attempt)
        self.assertEqual(worker.inbox.failures(), 1)
        self.assertTrue(await worker.step(self.api))
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 2)
        alert = self.one("SELECT payload FROM queue WHERE chat=?", ADMIN)[0]
        self.assertIn("ValidationError", alert)
        self.assertNotIn("Закрытый текст", alert)
        self.assertIn(
            "повторите",
            self.one("SELECT payload FROM queue WHERE chat=? AND method='sendMessage'", STUDENT)[0],
        )
        worker.inbox.store([(STUDENT, bad), (STUDENT, private)], now())
        self.assertFalse(await worker.step(self.api))
        worker.inbox.store([], due + 7 * 86400)
        self.assertFalse(self.one("SELECT 1 FROM incoming"))

    async def test_ingress_storage_error_and_restart_before_effects(self):
        self.existing_users_without_subscriptions(STUDENT, 33)
        item = self.raw_update(":toggle:2")
        other = self.raw_update(":toggle:1", 33)
        batch = [(STUDENT, item), (33, other)]
        self.db.execute("""CREATE TRIGGER stop_batch BEFORE INSERT ON incoming WHEN NEW.update_id=2
                         BEGIN SELECT RAISE(ABORT,'offline'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.receiver.inbox.store(batch, now())
        self.assertEqual(self.receiver.inbox.offset(now()), 0)
        self.assertFalse(self.one("SELECT * FROM incoming"))
        self.db.execute("DROP TRIGGER stop_batch")
        self.receiver.inbox.store(batch, now())
        self.receiver.inbox.store(batch, now())
        db = connect(restore(backup(self.directory), self.directory / "restored"))
        self.addCleanup(db.close)
        worker = Incoming(Receiver(db, TEAM, {ADMIN}, "demo"))
        for _ in range(2):
            self.assertTrue(await worker.step(self.api))
        self.assertFalse(await worker.step(self.api))
        self.assertEqual(dict(db.execute("SELECT person,topic FROM subscriptions")), {STUDENT: 2, 33: 1})
        self.assertEqual(worker.inbox.offset(now()), 3)

    async def test_effects_and_ack_rollback_together_then_retry_once(self):
        self.existing_users_without_subscriptions(STUDENT)
        item = self.raw_update(":toggle:2")
        inbox = self.receiver.inbox
        inbox.store([(STUDENT, item)], now())
        self.db.execute("""CREATE TRIGGER stop_ack BEFORE DELETE ON incoming
            BEGIN SELECT RAISE(ABORT,'forced failure'); END""")
        await Incoming(self.receiver).step(self.api)
        self.assertFalse(self.one("SELECT * FROM subscriptions"))
        self.assertFalse(self.one("SELECT * FROM queue"))
        self.db.execute("DROP TRIGGER stop_ack")
        worker = Incoming(Receiver(self.db, TEAM, {ADMIN}, "demo"))
        self.assertFalse(await worker.step(self.api))
        due = self.one("SELECT due FROM incoming")[0]
        with patch("sno.telegram.incoming.time.time", return_value=due):
            self.api.failure = RuntimeError("callback acknowledgement failed after commit")
            await worker.step(self.api)
        self.assertEqual(self.one("SELECT topic FROM subscriptions")[0], 2)
        self.assertFalse(self.one("SELECT * FROM incoming"))
        self.assertEqual(self.one("SELECT count(*) FROM queue")[0], 1)

    async def test_concurrent_file_download_preserves_order_without_blocking_another_chat(self):
        self.existing_users_without_subscriptions(STUDENT, 33)
        worker = Incoming(self.receiver)
        items = [self.raw_update(DOC), self.raw_update(":toggle:1"), self.raw_update(":toggle:2", 33)]
        worker.inbox.store([(chat_id(item), item) for item in items], now())
        started = asyncio.Event()
        release = asyncio.Event()

        async def download(*args, **kwargs):
            started.set()
            await release.wait()
            return b"fixture"

        with patch("sno.telegram.updates.download", download):
            task = asyncio.create_task(worker.step(self.api))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertFalse(self.db.in_transaction)
                self.assertTrue(await worker.step(self.api))
                self.assertEqual(tuple(self.one("SELECT * FROM subscriptions")), (33, 2))
                self.assertFalse(await worker.step(self.api))
            finally:
                release.set()
                await task
        self.assertTrue(await worker.step(self.api))
        self.assertFalse(self.one("SELECT * FROM incoming"))
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 1)
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 2)

    async def test_cancelled_worker_releases_reservation_and_honors_retry_after(self):
        item = self.raw_update(DOC)
        worker = Incoming(self.receiver)
        worker.inbox.store([(STUDENT, item)], now())
        with (
            patch("sno.telegram.updates.download", side_effect=asyncio.CancelledError),
            self.assertRaises(asyncio.CancelledError),
        ):
            await worker.step(self.api)
        self.assertFalse(worker.busy)
        self.assertEqual(self.one("SELECT attempts FROM incoming")[0], 0)
        limit = TelegramRetryAfter(SendMessage(chat_id=STUDENT, text="x"), "flood control", 90)
        start = now()
        with patch("sno.telegram.updates.download", side_effect=limit):
            await worker.step(self.api)
        self.assertGreaterEqual(self.one("SELECT due FROM incoming")[0], start + 90)
        self.assertFalse(await worker.step(self.api))

    async def test_malformed_delivery_and_scheduled_post_do_not_block_other_jobs(self):
        outbox = Outbox(self.db)
        outbox.enqueue(STUDENT, "unknown", {})
        outbox.enqueue(STUDENT, "sendMessage", {"text": "Доставлено"})
        await deliver(self.db, self.api, outbox.ready(now())[0], TEAM)
        self.assertEqual(self.one("SELECT status FROM queue WHERE id=1")[0], "failed")
        await deliver(self.db, self.api, outbox.ready(now())[0], TEAM)
        self.assertEqual(self.api.calls("sendMessage")[-1]["text"], "Доставлено")
        self.db.execute("INSERT INTO meta VALUES('migration','done')")
        posts = Publications(self.db)
        for i in range(2):
            number = posts.create(ADMIN, {"text": "Афиша"}, None)
            posts.schedule(number, now() - 1)
        self.db.execute("UPDATE posts SET payload='malformed' WHERE id=1")
        stop = asyncio.Event()
        task = asyncio.create_task(scheduler(self.db, stop))
        try:
            async with asyncio.timeout(2):
                while posts.get(2).status != "sent":
                    await asyncio.sleep(0.01)
            self.assertEqual(self.one("SELECT status FROM posts WHERE id=1")[0], "scheduled")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_external_writer_blocks_ack_not_a_second_telegram_send(self):
        outbox = Outbox(self.db)
        outbox.enqueue(STUDENT, "sendMessage", {"text": "Доставить ровно одну копию"})
        self.db.execute("PRAGMA busy_timeout=1")
        other = connect(self.directory / "sno.sqlite")
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        job = outbox.ready(now())[0]
        task = asyncio.create_task(deliver(self.db, self.api, job, TEAM))
        try:
            async with asyncio.timeout(1):
                while not self.api.calls("sendMessage"):
                    await asyncio.sleep(0.01)
            self.assertFalse(task.done())
        finally:
            other.execute("ROLLBACK")
        await asyncio.wait_for(task, 2)
        self.assertEqual(len(self.api.calls("sendMessage")), 1)
        self.assertEqual(self.one("SELECT status FROM queue")[0], "done")

    async def test_alert_rate_limit_and_rollback_on_repeated_failure(self):
        self.existing_users_without_subscriptions(STUDENT, 33, ADMIN)
        worker = Incoming(self.receiver)
        self.db.execute("""CREATE TRIGGER broken_input BEFORE INSERT ON subscriptions
            BEGIN SELECT RAISE(FAIL,'sensitive error'); END""")
        await self.update("/start")
        self.db.execute("UPDATE people SET state='live:100:1000'")
        for user in (STUDENT, 33):
            item = self.raw_update(":toggle:2", user)
            worker.inbox.store([(user, item)], now())
            self.db.execute("UPDATE incoming SET attempts=3 WHERE failed IS NULL")
            await worker.step(self.api)
        self.assertEqual(worker.inbox.failures(), 2)
        self.assertEqual(self.one("SELECT state FROM people WHERE id=?", STUDENT)[0], "")
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE chat=?", ADMIN)[0], 1)
        self.assertFalse(self.one("SELECT * FROM queue WHERE payload LIKE '%sensitive error%'"))
        await self.update("/admin", ADMIN)
        self.assertIn("Изолировано за 7 дней — 2", self.screen(ADMIN)["text"])

    async def test_parallel_chat_burst_processes_each_callback_once(self):
        self.existing_users_without_subscriptions(*range(100, 112))
        worker = Incoming(self.receiver)
        batch = []
        for index in range(120):
            user = 100 + index % 12
            batch.append((user, self.raw_update(f":toggle:{index // 12 + 1}", user)))
        for start in range(0, len(batch), 30):
            worker.inbox.store(batch[start : start + 30], now())
            worker.inbox.store(batch[start : start + 30], now())
        stop = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            for _ in range(2):
                group.create_task(worker.work(self.api, stop))
            async with asyncio.timeout(10):
                while self.one("SELECT 1 FROM incoming"):
                    await asyncio.sleep(0.01)
            stop.set()
            worker.wake.set()
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 120)
        self.assertEqual(len(self.api.calls("answerCallbackQuery")), 120)
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE status='ready'")[0], 12)

    async def test_single_worker_restart_and_cancellation(self):
        from main import supervise

        tries = []

        async def unstable(stop):
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("sensitive update")
            stop.set()

        with patch("main.pause") as pause, self.assertLogs("main", level="ERROR") as logs:
            await supervise(asyncio.Event(), unstable)
        pause.assert_awaited_once()
        self.assertEqual(len(tries), 2)
        self.assertNotIn("sensitive update", str(logs.output))

        async def cancelled(stop):
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await supervise(asyncio.Event(), cancelled)

    def test_sqlite_auto_rollback_preserves_original_error(self):
        with self.assertRaises(sqlite3.IntegrityError), transaction(self.db):
            self.db.execute("INSERT OR ROLLBACK INTO topics VALUES (1,'Duplicate')")
        self.assertFalse(self.db.in_transaction)

    async def test_confirmed_ticket_group_reply_and_version(self):
        await self.update("/start")
        await self.update(":subject:0")
        await self.update("Новая презентация")
        await self.update(DOC)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=?", TEAM))
        confirmation = self.button("send:")
        update = await self.update(confirmation)
        await self.receiver.receive(self.api, update)
        await self.update(confirmation)
        await self.flush()
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE chat=?", TEAM)[0], 2)
        card = self.one("SELECT * FROM queue WHERE chat=? ORDER BY id", TEAM)
        self.assertIn("Demo Example @demo_user", card["payload"])
        ref = self.one("SELECT message FROM queue WHERE chat=? AND method='sendDocument'", TEAM)[0]
        await self.update("Принято!", ADMIN, TEAM, ref)
        await self.update(":answer:3", 33, TEAM)
        self.assertEqual(self.one("SELECT status FROM cases")[0], "open")
        await self.update(":answer:3", ADMIN, TEAM)
        self.assertEqual(self.one("SELECT status FROM cases")[0], "answered")
        self.assertTrue(self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%Принято!%'", STUDENT))
        await self.update(":write:1")
        await self.update(DOC)
        await self.update(self.button("send:"))
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE ticket=1")[0], 4)
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 1)
        await self.update(":close:1", ADMIN, TEAM)
        self.assertEqual(self.one("SELECT status FROM cases")[0], "closed")

    async def test_isolation(self):
        await self.update("Тайный вопрос")
        await self.update(self.button("send:"))
        await self.update(":thread:1", 33)
        await self.update(":close:1", 33)
        await self.update(":close:1", ADMIN, -9876)
        await self.update(":newpost")
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=33 AND payload LIKE '%Тайный%'"))
        self.assertEqual(self.one("SELECT status FROM cases")[0], "open")
        self.assertFalse(self.one("SELECT 1 FROM posts"))
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=-9876"))

    async def test_new_users_follow_every_existing_topic_without_fake_manual_actions(self):
        self.db.execute("INSERT INTO topics(id,title) VALUES(37,'Астрофизика')")
        for user, first in ((STUDENT, "/start"), (33, "/subscriptions"), (44, "Мой вопрос")):
            await self.update(first, user)
            self.assertEqual(self.one("SELECT count(*) FROM subscriptions WHERE person=?", user)[0], 21)
            self.assertTrue(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=37", user))
        self.assertIn("21 из 21", self.screen(33)["text"])
        await self.update(":topics:0:2", 33)
        self.assertEqual(self.button_named("✓ Астрофизика", 33), ":toggle:37:2")
        self.assertFalse(self.one("SELECT 1 FROM audit_events WHERE action='subscribe'"))
        posts = Publications(self.db)
        post = posts.create(ADMIN, {"text": "Анонс"}, None)
        posts.toggle_topic(post, 1)
        posts.toggle_topic(post, 37)
        self.assertCountEqual(posts.subscribers(post), [STUDENT, 33, 44])

    async def test_defaults_do_not_reset_choices_on_restart_or_unblock(self):
        await self.update("/subscriptions")
        await self.update(self.button("toggle:1:"))
        await self.update("/start", 33)
        await self.update(":mute", 33)
        await self.update(self.button("unsub:", 33), 33)
        self.db.execute("UPDATE people SET blocked=1")
        initialize(self.db, 999, TEAM)
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        for user, expected in ((STUDENT, 19), (33, 0)):
            await self.update("/start", user)
            await self.update("/subscriptions", user)
            self.assertIn(f"{expected} из 20", self.screen(user)["text"])
            self.assertFalse(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=1", user))
            self.assertEqual(self.one("SELECT blocked FROM people WHERE id=?", user)[0], 0)

    async def test_failed_registration_does_not_leave_partial_subscriptions(self):
        self.db.execute("""CREATE TRIGGER stop_defaults BEFORE INSERT ON subscriptions WHEN NEW.topic=10
                         BEGIN SELECT RAISE(FAIL,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.update("/start")
        self.assertFalse(self.one("SELECT 1 FROM people"))
        self.assertFalse(self.one("SELECT 1 FROM subscriptions"))
        self.db.execute("DROP TRIGGER stop_defaults")
        await Incoming(self.receiver).step(self.api)
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions WHERE person=?", STUDENT)[0], 20)

    async def test_subscription_grid_and_safe_unsubscribe(self):
        self.existing_users_without_subscriptions(STUDENT)
        await self.update("/subscriptions")
        grid = self.screen()["reply_markup"]["inline_keyboard"]
        self.assertEqual([len(row) for row in grid[:5]], [2] * 5)
        self.assertIn("0 из 20", self.screen()["text"])
        self.assertNotIn("mute", str(grid))
        await self.update(self.button("toggle:1:"))
        self.assertIn("Афиша недели", self.api.calls("answerCallbackQuery")[-1]["text"])
        await self.update(self.button("topics:0:1"))
        await self.update(self.button("toggle:13:"))
        await self.update(self.button("mute:"))
        old = self.button("unsub:")
        self.assertIn("2 из 20", self.screen()["text"])
        await self.update(self.button("topics:0:1"))
        await self.update(old)
        self.assertIn("2/2", self.screen()["text"])
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 2)
        await self.update(":mute")
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 2)
        await self.update("отмена")
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        await self.update(":mute")
        await self.update(old)
        self.assertEqual(self.one("SELECT count(*) FROM subscriptions")[0], 2)
        confirm = self.button("unsub:")
        await self.update(confirm)
        self.assertFalse(self.one("SELECT 1 FROM subscriptions"))
        await self.update(":toggle:2")
        await self.update(confirm)
        self.assertEqual(self.one("SELECT topic FROM subscriptions")[0], 2)

    async def test_seed_topics_preserves_existing_ids_and_custom_subscriptions(self):
        self.existing_users_without_subscriptions(STUDENT)
        self.db.execute("DELETE FROM topics WHERE id>10")
        self.db.execute("INSERT INTO topics VALUES (11,'Астрофизика'),(12,'стажировки'),(13,'Экскурсии')")
        await self.update(":toggle:11")
        initialize(self.db, 999, TEAM)
        initialize(self.db, 999, TEAM)
        titles = dict(self.db.execute("SELECT id,title FROM topics"))
        self.assertEqual(len(titles), 21)
        self.assertEqual(titles[11], "Астрофизика")
        self.assertEqual(titles[12], "стажировки")
        self.assertEqual(titles[13], "Экскурсии")
        self.assertIn("Хакатоны", titles.values())
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT * FROM subscriptions")], [(STUDENT, 11)])
        await self.update(":addtopic", ADMIN)
        await self.update("Стажировки", ADMIN)
        self.assertIn("уже есть", self.screen(ADMIN)["text"])
        self.assertEqual(self.one("SELECT count(*) FROM topics")[0], 21)

    async def test_quick_schedule_requires_confirmation_and_survives_restart(self):
        self.existing_users_without_subscriptions(STUDENT, ADMIN)
        start = int(dt.datetime(2030, 12, 31, 23, 30, tzinfo=MOSCOW).timestamp())
        with patch("sno.telegram.updates.time.time", return_value=start):
            await self.update("/post", ADMIN)
            await self.update("Зимняя школа", ADMIN)
            await self.update(":aud:1:1", ADMIN)
            await self.update(":post:1", ADMIN)
            await self.update(self.button("when:", ADMIN), ADMIN)
            await self.update("01.01.2020 10:00", ADMIN)
            self.assertIn("будущая дата", self.screen(ADMIN)["text"])
            await self.update(":quick:1:9999999999999999", ADMIN)
            self.assertIn("недоступно", self.api.calls("answerCallbackQuery")[-1]["text"])
            await self.update(self.button("quick:1:", ADMIN), ADMIN)
            self.assertIn("01.01.2031 00:30 МСК", self.screen(ADMIN)["text"])
            self.assertIn("Подписчиков пока нет", self.screen(ADMIN)["text"])
            self.assertEqual(Publications(self.db).get(1).status, "draft")
            await self.update(self.button("publish:", ADMIN), ADMIN)
            await self.update("/admin", ADMIN)
            self.assertIn("Отложенные · 1", str(self.screen(ADMIN)))
            await self.update(self.button("scheduled", ADMIN), ADMIN)
            await self.update(self.button("post:", ADMIN), ADMIN)
            await self.update(self.button("unschedule:", ADMIN), ADMIN)
            self.assertIsNone(Publications(self.db).get(1).due)
            await self.update(self.button("when:", ADMIN), ADMIN)
            due = int(dt.datetime(2031, 1, 1, 10, tzinfo=MOSCOW).timestamp())
            await self.update(self.button(f"quick:1:{due}", ADMIN), ADMIN)
            self.assertIn(stamp(due), self.screen(ADMIN)["text"])
            await self.update(self.button("publish:", ADMIN), ADMIN)
        await self.update(":toggle:1")
        db = connect(self.directory / "sno.sqlite")
        self.addCleanup(db.close)
        initialize(db, 999, TEAM)
        posts = Publications(db)
        self.assertEqual(posts.get(1).due, due)
        with transaction(db):
            publish_due(posts, Outbox(db), due - 1)
            self.assertFalse(posts.feed())
            publish_due(posts, Outbox(db), due)
            publish_due(posts, Outbox(db), due + 1)
        self.assertEqual(posts.feed()[0].id, 1)
        self.assertEqual([r[0] for r in db.execute("SELECT chat FROM queue WHERE post=1")], [STUDENT])

    async def test_expired_time_cannot_publish_immediately(self):
        await self.update("/post", ADMIN)
        await self.update("Анонс", ADMIN)
        await self.update(":aud:1:2", ADMIN)
        await self.update(":when:1", ADMIN)
        choice = self.button("quick:1:", ADMIN)
        due = int(choice.split(":")[-1])
        with patch("sno.telegram.updates.time.time", return_value=due):
            await self.update(choice, ADMIN)
            self.assertIn("уже прошло", self.screen(ADMIN)["text"])
            await self.update(self.button("quick:1:", ADMIN), ADMIN)
            confirm = self.button("publish:1:", ADMIN)
        with patch("sno.telegram.updates.time.time", return_value=int(confirm.split(":")[-1])):
            await self.update(confirm, ADMIN)
            self.assertIn("уже прошло", self.screen(ADMIN)["text"])
            self.assertEqual(Publications(self.db).get(1).status, "draft")
            self.assertFalse(self.one("SELECT 1 FROM queue WHERE post=1"))

    async def test_publications_show_real_status_first_and_keep_review_out_of_drafts(self):
        posts = Publications(self.db)
        due = int(dt.datetime(2030, 5, 24, 18, tzinfo=MOSCOW).timestamp())
        for title in ("Кружки", "Без темы\nдлинный текст " * 8, "Школа", "Конкурс", "Афиша"):
            number = posts.create(ADMIN, {"text": title}, None)
            if number != 2:
                posts.toggle_topic(number, 1)
        posts.submit_review(1, now())
        posts.schedule(3, due + 3600)
        posts.schedule(4, due)
        posts.mark_published(5, due - 86400)
        for topic in range(2, 21):
            posts.toggle_topic(5, topic)
        posts.create(33, {"text": "Чужой пост"}, None)
        await self.update("/admin", ADMIN)
        await self.update(self.button("posts", ADMIN), ADMIN)
        keyboard = self.screen(ADMIN)["reply_markup"]["inline_keyboard"]
        labels = [r[0]["text"] for r in keyboard if r[0]["callback_data"].startswith("post:")]
        self.assertTrue(labels[0].startswith("✏️ Черновик · №2 Без темы"))
        self.assertNotIn("\n", labels[0])
        self.assertEqual(
            labels[1:],
            [
                "🟡 Проверка · №1 Афиша недели",
                "📅 24.05 18:00 · №4 Афиша недели",
                "📅 24.05 19:00 · №3 Афиша недели",
                "✅ Опубликован · №5 Афиша недели +19",
            ],
        )
        await self.update(self.button("post:5", ADMIN), ADMIN)
        self.assertIn("✅ Опубликован · №5 · 23.05.2030 18:00 МСК", self.screen(ADMIN)["text"])
        await self.update("/drafts", ADMIN)
        self.assertNotIn("post:1", str(self.screen(ADMIN)))
        await self.update(":posts", ADMIN)
        await self.update(self.button("post:1", ADMIN), ADMIN)
        await self.update(self.button("withdraw:", ADMIN), ADMIN)
        await self.update("/drafts", ADMIN)
        self.assertIn("post:1", str(self.screen(ADMIN)))

    async def test_publications_reach_older_posts_and_return_to_same_page(self):
        posts = Publications(self.db)
        for i in range(21):
            number = posts.create(ADMIN, {"text": f"Пост {i}"}, None)
            posts.mark_published(number, 1700000000 + i)
        await self.update(":posts", ADMIN)
        self.assertEqual(self.button("post:", ADMIN), ":post:21")
        await self.update(self.button("posts:1", ADMIN), ADMIN)
        await self.update(self.button("posts:2", ADMIN), ADMIN)
        self.assertNotIn("posts:3", str(self.screen(ADMIN)))
        await self.update(self.button("post:1:", ADMIN), ADMIN)
        await self.update(self.button("posts:", ADMIN), ADMIN)
        self.assertEqual(self.button("post:", ADMIN), ":post:5:2")
        await self.update(self.button("posts:1", ADMIN), ADMIN)
        self.assertEqual(self.button("post:", ADMIN), ":post:13:1")

    async def test_scheduled_list_is_personal_and_ordered(self):
        posts = Publications(self.db)
        for i in range(23):
            number = posts.create(ADMIN, {"text": f"Тема {i}"}, None)
            posts.schedule(number, 4102444800 + i * 60)
        other = posts.create(33, {"text": "Чужой пост"}, None)
        posts.schedule(other, 4102444800)
        await self.update(":scheduled", ADMIN)
        self.assertEqual(self.button("post:", ADMIN), ":post:1")
        self.assertNotIn("Чужой пост", str(self.screen(ADMIN)))
        await self.update(self.button("scheduled:1", ADMIN), ADMIN)
        self.assertEqual(self.button("post:", ADMIN), ":post:9")
        await self.update(self.button("scheduled:2", ADMIN), ADMIN)
        self.assertIn("post:23", str(self.screen(ADMIN)))
        self.assertNotIn("scheduled:3", str(self.screen(ADMIN)))

    async def test_post_with_entities_and_button_schedule(self):
        self.existing_users_without_subscriptions(STUDENT, 33, ADMIN)
        await self.update(":toggle:1")
        await self.update(":toggle:1", 33)
        await self.update("/post", ADMIN)
        entity = {"type": "bold", "offset": 3, "length": 5}
        await self.update({"text": "📅 Афиша", "entities": [entity]}, ADMIN)
        await self.update(":aud:1:1", ADMIN)
        await self.update(":button:1", ADMIN)
        await self.update("Сайт | https://sno.mephi.ru", ADMIN)
        await self.update(":when:1", ADMIN)
        await self.update("30.12.2099 18:00", ADMIN)
        due = int(self.one("SELECT state FROM people WHERE id=?", ADMIN)[0].split(":")[-1])
        await self.update(f":publish:1:{due}", ADMIN)
        with transaction(self.db):
            publish_due(Publications(self.db), Outbox(self.db), now())
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE post=1"))
        with transaction(self.db):
            publish_due(Publications(self.db), Outbox(self.db), due)
            publish_due(Publications(self.db), Outbox(self.db), due)
        await self.update(":mute", 33)
        await self.update(self.button("unsub:", 33), 33)
        await self.flush()
        post = self.one("SELECT * FROM queue WHERE post=1 AND chat=?", STUDENT)
        self.assertEqual(post["status"], "done")
        body = json.loads(post["payload"])
        self.assertEqual(body["entities"], [entity])
        self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["url"], "https://sno.mephi.ru")
        self.assertEqual(self.one("SELECT status FROM queue WHERE post=1 AND chat=33")[0], "skipped")
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE post=1")[0], 2)

    async def test_backup_restore_and_retry(self):
        await self.update(DOC)
        await self.update(self.button("send:"))
        job = self.one("SELECT * FROM queue WHERE chat=?", TEAM)
        self.api.failure = TelegramRetryAfter(SendMessage(chat_id=TEAM, text="x"), "flood control", 120)
        await deliver(self.db, self.api, job, TEAM)
        archive = backup(self.directory)
        dest = self.directory / "new"
        path = restore(archive, dest)
        restored = connect(path)
        self.addCleanup(restored.close)
        self.assertEqual(restored.execute("SELECT content FROM files").fetchone()[0], b"pdf fixture")
        self.assertEqual(setting(restored, "offset"), "3")
        retry = restored.execute("SELECT * FROM queue WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(retry["status"], "ready")
        self.assertGreater(retry["due"], now() + 100)
        with self.assertRaises(FileExistsError):
            restore(archive, dest)
        with self.assertRaises(ValueError):
            initialize(restored, 999, -999)

    async def test_cancel_draft_and_state(self):
        await self.update(":alias")
        await self.update("М.")
        await self.update("Материалы")
        await self.update(DOC)
        await self.update(":preview:1")
        self.assertEqual(self.one("SELECT alias FROM cases")[0], "М.")
        await self.update(":discard:1")
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        self.assertFalse(self.one("SELECT 1 FROM entries"))
        self.assertFalse(self.one("SELECT 1 FROM files"))

    async def test_composer_preserves_text_entities_files_and_individual_links(self):
        async def edit(message):
            await self.update(message, ADMIN)

        await edit("/post")
        await edit({"text": "Афиша", "entities": [{"type": "bold", "offset": 0, "length": 5}]})
        await edit(":aud:1:1")
        await edit(":media:1")
        await edit({"photo": [{"file_id": "photo", "file_unique_id": "p", "width": 10, "height": 10}]})
        await edit(":layout:1")
        await edit(":button:1")
        await edit("Открыть | https://sno.mephi.ru")
        await edit(":button:1")
        await edit("Вторая | https://mephi.ru")
        await edit(":button:1:2")
        await edit("Афиша | https://sno.mephi.ru/events")
        await edit(":unlink:1:1")
        await edit(":view:1")
        post = Publications(self.db).get(1)
        self.assertEqual(post.links, (Link("Афиша", "https://sno.mephi.ru/events"),))
        self.assertTrue(post.payload["show_caption_above_media"])
        self.assertEqual(post.payload["caption_entities"][0]["type"], "bold")
        await edit(":text:1")
        await edit("Другая подпись")
        self.assertEqual(Publications(self.db).get(1).payload["photo"], "photo")
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 1)
        await edit(":detach:1")
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 0)
        await edit(":layout:1")
        post = Publications(self.db).get(1)
        self.assertTrue(post.payload["link_preview_options"]["is_disabled"])
        self.assertEqual(post.payload["text"], "Другая подпись")

    async def test_week_and_news_only_show_confirmed_posts(self):
        await self.update("/post", ADMIN)
        await self.update("Афиша текущей недели", ADMIN)
        await self.update(":aud:1:1", ADMIN)
        await self.update(":read:1")
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%текущей%'", STUDENT))
        await self.update(":now:1", ADMIN)
        await self.update(":publish:1:0", ADMIN)
        await self.update("/week")
        await self.update("/news")
        await self.update(":read:1")
        deliveries = self.db.execute(
            "SELECT method,post FROM queue WHERE chat=? AND payload LIKE '%текущей%'", (STUDENT,)
        )
        self.assertCountEqual(
            [tuple(row) for row in deliveries], [("sendMessage", 1), ("screen", None), ("screen", None)]
        )
        await self.update(":remove:1", ADMIN)
        self.assertEqual(Publications(self.db).get(1).status, "sent")

    async def test_delivery_is_scoped_to_one_group_and_one_responder(self):
        await self.update("Мой вопрос")
        await self.update(self.button("send:"))
        await self.update("/inbox", ADMIN, TEAM)
        await self.update(":take:1", ADMIN, TEAM)
        await self.update(":take:1", 33, TEAM)
        await self.update(":thread:1", 33, -999)
        await self.update("/inbox", 33, -999)
        await self.update(":mine")
        await self.update(":case:1")
        self.assertEqual(self.one("SELECT assigned FROM cases")[0], ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=-999"))
        self.assertTrue(self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%в работе%'", STUDENT))

    async def test_screenshot_path_reuses_one_menu(self):
        await self.update("/start")
        await self.flush()
        panel = self.api.calls("sendMessage")[0]
        self.assertIn("СНО", panel["text"])
        for action in (":mine", ":ask", ":home", ":subs", ":toggle:2:0", ":home"):
            await self.update(action, source=201)
            await self.flush()
        self.assertEqual(len(self.api.calls("sendMessage")), 1)
        edits = self.api.calls("editMessageText")
        self.assertEqual(len(edits), 6)
        self.assertTrue(all(call["message_id"] == 201 for call in edits))
        self.assertEqual(len(self.api.calls("answerCallbackQuery")), 6)
        self.assertEqual(len(self.api.calls("deleteMessage")), 0)

    async def test_screen_recovery_and_burst(self):
        await self.update("/start")
        await self.flush()
        await self.update("Материалы", source=202)
        await self.update(DOC, source=203)
        await self.update("Новая версия", source=204)
        await self.flush()
        self.assertEqual(len(self.api.calls("sendMessage")), 2)
        self.assertEqual(self.api.calls("deleteMessage")[0]["message_id"], 201)
        screen_id = Outbox(self.db).visible_screen(STUDENT)[0]
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        await self.update(":preview:1", source=screen_id)
        await self.flush()
        self.assertEqual(len(self.api.calls("sendMessage")), 2)
        self.assertIn("Новая версия", Outbox(self.db).visible_screen(STUDENT)[1]["text"])
        self.assertEqual(self.api.calls("sendDocument"), [])

    async def test_missing_screen_recreates_and_noop_is_silent(self):
        await self.update("/menu")
        await self.flush()
        await self.update(":home", source=201)
        await self.flush()
        self.assertEqual(self.api.calls("editMessageText"), [])
        await self.update(":mine", source=201)
        original = self.api.edit_message_text

        async def missing(**kwargs):
            raise TelegramBadRequest(
                SendMessage(chat_id=STUDENT, text="x"), "Bad Request: message to edit not found"
            )

        self.api.edit_message_text = missing
        await self.flush()
        self.api.edit_message_text = original
        self.assertEqual(len(self.api.calls("sendMessage")), 2)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE status='failed'"))

    async def test_audience_combines_pages_and_checks_remaining_subscriptions(self):
        self.existing_users_without_subscriptions(STUDENT, 33, 44, 55, ADMIN)
        for person, selected in ((STUDENT, (1, 13)), (33, (13,)), (44, (1,)), (55, (2,))):
            for topic in selected:
                await self.update(f":toggle:{topic}", person)
        await self.update("/post", ADMIN)
        await self.update("Афиша по двум темам", ADMIN)
        await self.update(":aud:1:1", ADMIN)
        await self.update(":topics:1:1", ADMIN)
        await self.update(":aud:1:13", ADMIN)
        await self.flush()
        body = Outbox(self.db).visible_screen(ADMIN)[1]
        self.assertIn("2/2", body["text"])
        self.assertIn("получателей — 3", body["text"])
        buttons = [button["text"] for row in body["reply_markup"]["inline_keyboard"] for button in row]
        self.assertIn("✓ Экскурсии", buttons)
        self.assertIn("Готово", buttons)
        await self.update(":aud:1:13", ADMIN)
        self.assertEqual(Publications(self.db).audience_size(1), 2)
        await self.update(":aud:1:13", ADMIN)
        await self.update(":post:1", ADMIN)
        await self.update(":now:1", ADMIN)
        await self.update(":publish:1:0", ADMIN)
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE post=1")[0], 3)
        await self.update(":toggle:1", STUDENT)
        await self.update(":mute", 33)
        await self.update(self.button("unsub:", 33), 33)
        await self.flush()
        self.assertEqual(
            dict(self.db.execute("SELECT chat,status FROM queue WHERE post=1")),
            {STUDENT: "done", 33: "skipped", 44: "done"},
        )
        self.assertEqual(len(Publications(self.db).feed()), 1)
        self.assertEqual(Publications(self.db).weekly(0).id, 1)

    async def test_topic_selection_survives_migration_and_restart(self):
        self.db.execute("ALTER TABLE posts ADD COLUMN topic INTEGER REFERENCES topics")
        self.db.execute("""INSERT INTO posts(author,payload,topic,status,due)
                           VALUES (22,'{}',4,'scheduled',9999999999),(22,'{}',1,'draft',NULL)""")
        initialize(self.db, 999, TEAM)
        posts = Publications(self.db)
        self.assertEqual([topic.id for topic in posts.get(1).topics], [4])
        await self.update(":aud:1:2", ADMIN)
        self.assertEqual([topic.id for topic in posts.get(1).topics], [4])
        await self.update(":aud:2:1", ADMIN)
        initialize(self.db, 999, TEAM)
        self.assertFalse(posts.get(2).topics)
        await self.update(":now:2", ADMIN)
        self.assertEqual(posts.get(2).status, "draft")

    async def open_chat(self):
        await self.update("Материалы конференции")
        await self.update(self.button("send:"))
        await self.flush()
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", ADMIN, TEAM, source=ref)
        self.assertEqual(self.api.calls("answerCallbackQuery")[-1]["url"], "https://t.me/demo?start=talk_1")
        await self.update("/start talk_1", ADMIN)
        self.assertIn("Материалы конференции", self.screen(ADMIN)["text"])
        await self.update(self.button("begin:", ADMIN), ADMIN)
        await self.flush()
        return ref

    async def test_private_dialog_two_people_pause_restart_close(self):
        ref = await self.open_chat()
        self.assertEqual(self.api.calls("editMessageReplyMarkup")[-1]["message_id"], ref)
        await self.update(":resume:1")
        await self.flush()
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        self.api.sent.clear()
        await self.update("Уточните дату", ADMIN)
        await self.update(DOC)
        await self.flush()
        messages = self.api.calls("sendMessage")
        self.assertEqual([(m["chat_id"], m["text"]) for m in messages], [(STUDENT, "Уточните дату")])
        self.assertNotIn("reply_markup", messages[0])
        self.assertEqual(self.api.calls("sendDocument")[0]["chat_id"], ADMIN)
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE draft=0")[0], 3)
        await self.update("/post", ADMIN)
        await self.update("Секретный черновик", ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE payload LIKE '%Секретный%'"))
        await self.update("/chat", ADMIN)
        await self.update("/end")
        self.assertIn("закрыто", self.screen()["text"])
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(self.one("SELECT status FROM cases")[0], "closed")
        await self.update("Новый вопрос", ADMIN)
        self.assertEqual(self.one("SELECT status FROM cases WHERE id=2")[0], "draft")
        await self.flush()
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE status='failed'"))

    async def test_invites_are_bound_to_team_user_and_expire(self):
        await self.update("Только для команды")
        await self.update(self.button("send:"))
        await self.flush()
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", STUDENT, TEAM, source=ref)
        await self.update(":talk:1", 33, -9876, source=ref)
        await self.update(":talk:1", ADMIN, TEAM, source=ref)
        await self.update("/start talk_1", 33)
        await self.update(":begin:1", 33)
        await self.update(":resume:1", 33)
        self.assertNotIn("Только для команды", self.screen(33)["text"])
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.db.execute("UPDATE invitations SET expires=0")
        await self.update(":begin:1", ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.receiver.directory.import_roles({33}, Role.MODERATOR)
        for person in (33, ADMIN):
            await self.update(":talk:1", person, TEAM, source=ref)
            await self.update("/chat", person)
        for person in (33, ADMIN):
            await self.update(":begin:1", person)
        self.assertEqual(self.one("SELECT responder FROM dialogs")[0], 33)
        await self.update(":close:1", ADMIN, TEAM, source=ref)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(self.one("SELECT state FROM people WHERE id=33")[0], "")

    async def test_native_reply_pause_and_idle_timeout(self):
        await self.open_chat()
        message = self.one("SELECT message FROM queue WHERE chat=? AND ticket=1", STUDENT)[0]
        await self.update("Первый ответ", ref=message)
        await self.update(self.button("release:"))
        await self.update("Второй ответ")
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE side='student' AND draft=0")[0], 3)
        self.db.execute("UPDATE people SET state='live:1:1' WHERE id=?", (STUDENT,))
        await self.update("После паузы")
        self.assertIn("не отправлено", self.screen()["text"])
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE draft=0 AND payload LIKE '%После паузы%'"))
        await self.update("/chat")
        await self.update("/menu")
        self.assertIn("Открыто обращение №1", self.screen()["text"])
        await self.update("Не пересылать")
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE draft=0 AND payload LIKE '%Не пересылать%'"))

    async def test_review_caption_edit_file_removal_and_version(self):
        await self.update(DOC)
        previous = self.button("send:")
        review = self.screen()
        self.assertIn("📎 project.pdf · 11 Б", review["text"])
        self.assertIn("Моя работа", review["text"])
        self.assertNotIn("Файл 1", review["text"])
        self.assertEqual(review["reply_markup"]["inline_keyboard"][0][0]["style"], "primary")
        await self.update(self.button("revise:"))
        await self.update(self.button("reword:"))
        await self.update({"text": "📚 Новая", "entities": [{"type": "bold", "offset": 3, "length": 5}]})
        await self.update(previous)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=?", TEAM))
        await self.update(":refile:1:1", 33)
        self.assertEqual(self.one("SELECT state FROM people WHERE id=33")[0], "")
        await self.update(":refile:1:1")
        await self.update({"document": {"file_id": "new", "file_unique_id": "newid", "file_name": "new.pdf"}})
        self.assertIn("Новая", self.screen()["text"])
        self.assertFalse(self.one("SELECT 1 FROM files WHERE uid='uid1'"))
        await self.update("Лишнее")
        await self.update(":omit:1:2")
        await self.update(self.button("send:"))
        await self.flush()
        send = self.api.calls("sendDocument")[0]
        self.assertEqual(send["document"], "new")
        self.assertNotIn("Лишнее", send["caption"])
        self.assertIn("Новая", send["caption"])
        offset = send["caption_entities"][-1]["offset"]
        self.assertEqual(send["caption"].encode("utf-16-le")[offset * 2 :].decode("utf-16-le"), "Новая")
        self.assertEqual(self.one("SELECT count(*) FROM queue WHERE chat=?", TEAM)[0], 1)
        await self.update(":omit:1:1")
        self.assertEqual(self.one("SELECT count(*) FROM entries")[0], 1)

    async def test_signature_is_previewed_optional_and_frozen_after_submit(self):
        await self.update("Первый вопрос")
        self.assertIn("Demo Example @demo_user", self.screen()["text"])
        await self.update(self.button("alias:"))
        await self.update(self.button("reset:"))
        self.assertNotIn("demo_user", self.screen()["text"])
        await self.update(self.button("send:"))
        await self.update("Второй вопрос")
        self.assertIn("Без имени", self.screen()["text"])
        await self.update(self.button("alias:"))
        await self.update("Иванов Иван Иванович")
        self.assertIn("Иванов Иван Иванович", self.screen()["text"])
        await self.update(self.button("send:"))
        await self.update(":profile:1")
        self.assertEqual(self.one("SELECT alias FROM cases WHERE id=1")[0], "")
        self.assertEqual(self.one("SELECT alias FROM cases WHERE id=2")[0], "Иванов Иван Иванович")
        await self.flush()
        cards = [x for x in self.api.calls("sendMessage") if x["chat_id"] == TEAM]
        self.assertIn("Без имени", cards[0]["text"])
        self.assertIn("Иванов Иван Иванович", cards[1]["text"])
        self.assertNotIn("demo_user", str(cards))
        self.assertNotIn("contact:", str(cards[0]["reply_markup"]))
        self.assertIn(
            {"text": "Автор", "callback_data": "contact:2"},
            cards[1]["reply_markup"]["inline_keyboard"][1],
        )
        with patch.object(self.api, "get_chat") as get_chat:
            await self.update("/start contact_1", ADMIN)
            self.assertIn("неактуальна", self.screen(ADMIN)["text"])
            get_chat.assert_not_called()

    async def test_author_contact_uses_current_telegram_profile_and_checks_access(self):
        await self.ticket_with_history(2)
        card = Outbox(self.db).card(TEAM, 1)
        await self.update(":contact:1", STUDENT, TEAM, source=card)
        self.assert_denied(f"tg://user?id={ADMIN}")
        await self.update(":contact:1", ADMIN, TEAM, source=card)
        self.assertEqual(
            self.api.calls("answerCallbackQuery")[-1]["url"], "https://t.me/demo?start=contact_1"
        )
        await self.update("/start history_1", ADMIN)
        self.assertIn("https://t.me/demo?start=contact_1", str(self.screen(ADMIN)))
        info = ChatFullInfo.model_validate(
            {
                "id": STUDENT,
                "type": "private",
                "username": "latest_handle",
                "accent_color_id": 0,
                "max_reaction_count": 0,
                "accepted_gift_types": dict.fromkeys(
                    (
                        "unlimited_gifts",
                        "limited_gifts",
                        "unique_gifts",
                        "premium_subscription",
                        "gifts_from_channels",
                    ),
                    False,
                ),
            }
        )
        with patch.object(self.api, "get_chat", return_value=info) as get_chat:
            await self.update("/start contact_1", STUDENT)
            self.assertIn("Недостаточно прав", self.screen(STUDENT)["text"])
            get_chat.assert_not_called()
            await self.update("/start contact_1", ADMIN)
            get_chat.assert_awaited_once_with(STUDENT)
            self.assertIn("https://t.me/latest_handle", str(self.screen(ADMIN)))
            self.assertNotIn("https://t.me/demo_user", str(self.screen(ADMIN)))
            get_chat.return_value = info.model_copy(update={"username": None})
            await self.update("/start contact_1", ADMIN)
            self.assertIn(f"tg://user?id={STUDENT}", str(self.screen(ADMIN)))
            get_chat.return_value = info.model_copy(update={"username": None, "has_private_forwards": True})
            await self.update("/start contact_1", ADMIN)
            self.assertIn("ограничил доступ", self.screen(ADMIN)["text"])
            self.assertNotIn("tg://user", str(self.screen(ADMIN)))
            get_chat.side_effect = TelegramBadRequest(GetChat(chat_id=STUDENT), "chat not found")
            await self.update("/start contact_1", ADMIN)
            self.assertIn("Ответить можно через бота", self.screen(ADMIN)["text"])
        await self.update(":close:1", ADMIN, TEAM, source=card)
        await self.flush()
        edit = self.api.calls("editMessageReplyMarkup")[-1]
        self.assertIn("contact:1", str(edit["reply_markup"]))
        self.assertIn("Закрыто", str(edit["reply_markup"]))

    async def test_overflow_clips_only_preview_and_replaces_text(self):
        await self.update("Первый текст")
        await self.update(self.button("revise:"))
        await self.update("Новый текст")
        self.assertIn("Новый текст", self.screen()["text"])
        for _ in range(10):
            await self.update("⚡" * 4096)
        self.assertLess(len(self.screen()["text"]), 4096)
        self.assertIn("не добавлено", self.screen()["text"])
        await self.update(self.button("send:"))
        self.assertEqual(self.one("SELECT count(*) FROM entries")[0], 10)
        self.assertEqual(len(json.loads(self.one("SELECT payload FROM entries WHERE id=2")[0])["text"]), 4096)

    async def test_unjoined_student_can_confirm_without_retyping(self):
        await self.open_chat()
        message = self.one("SELECT message FROM queue WHERE chat=? AND ticket=1", STUDENT)[0]
        await self.update("Уточнение до входа", ref=message)
        old = self.button("release:")
        await self.update(DOC)
        await self.update(old)
        await self.update(":thread:1", ADMIN, TEAM)
        self.assertFalse(
            self.one(
                "SELECT 1 FROM queue WHERE chat IN (?,?) AND payload LIKE '%Уточнение до входа%'", TEAM, ADMIN
            )
        )
        await self.update(self.button("release:"))
        await self.update(old)
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE side='held'"))
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE side='student' AND draft=0")[0], 3)
        await self.flush()
        self.assertEqual(self.api.calls("sendDocument")[-1]["chat_id"], ADMIN)
        self.assertEqual(
            self.one(
                "SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%Уточнение до входа%'", ADMIN
            )[0],
            1,
        )

    async def test_optional_name_on_welcome_without_registration(self):
        await self.update("/start")
        self.assertIn("ФИО", self.screen()["text"])
        self.assertNotIn("Demo Example", self.screen()["text"])
        await self.update(self.button("account"))
        self.assertIn("Demo Example @demo_user", self.screen()["text"])
        await self.update(self.button("name"))
        await self.update("Петров Пётр Сергеевич")
        self.assertIn("Петров Пётр Сергеевич", self.screen()["text"])
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        await self.update("Как попасть в кружок?")
        self.assertIn("Петров Пётр Сергеевич", self.screen()["text"])
        await self.update("/name")
        await self.update(self.button("hidename"))
        await self.update("Второй вопрос")
        self.assertIn("Без имени", self.screen()["text"])
        await self.update("/name")
        await self.update(self.button("usename"))
        self.assertIn("@demo_user", self.screen()["text"])
        await self.update("/start", 33)
        await self.update("Вопрос без регистрации", 33)
        self.assertIn("Вопрос без регистрации", self.screen(33)["text"])

    async def test_close_is_immediate_and_reversible_even_after_help_or_restart(self):
        await self.open_chat()
        await self.update(":resume:1")
        await self.flush()
        close = self.button("end:")
        await self.update(close)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertIn("30 секунд", self.screen()["text"])
        undo = self.button("undo:")
        await self.update("/help")
        self.assertEqual(self.button("undo:"), undo)
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        await self.update(undo, ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        await self.update(undo)
        self.assertEqual(self.one("SELECT status FROM cases")[0], "working")
        self.assertFalse(self.one("SELECT 1 FROM people WHERE state LIKE 'live:%'"))
        await self.update(close)
        self.assertTrue(self.one("SELECT 1 FROM dialogs"))
        await self.update("Завершить диалог")
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        latest = self.button("undo:")
        await self.update(undo)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.db.execute("UPDATE dialog_undo SET expires=0")
        await self.update(latest)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(self.one("SELECT count(*) FROM entries")[0], 1)
        self.assertEqual(
            tuple(self.one("SELECT actor,detail FROM audit_events WHERE action='ticket_reopen'")),
            (None, "Автор обращения"),
        )
        await self.flush()
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE status='failed'"))

    async def test_menu_sequence_and_no_accidental_forwarding(self):
        await self.open_chat()
        await self.update("/menu", ADMIN)
        await self.update("Другая тема", ADMIN)
        self.assertIn("Проверьте вопрос", self.screen(ADMIN)["text"])
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE ticket=1 AND payload LIKE '%Другая тема%'"))
        await self.update("/menu", ADMIN)
        await self.update("/help", ADMIN)
        self.assertIn("№1", self.screen(ADMIN)["text"])
        self.assertEqual(self.button("team", ADMIN), ":team")
        await self.update("/chat", ADMIN)
        await self.update("⏸ Пауза", ADMIN)
        self.assertEqual(self.button("resume", ADMIN), ":resume:1")
        for cmd in (
            "/menu",
            "Завершить диалог",
            "/menu",
            "/chat",
            "Завершить диалог",
            "/start",
            "/end",
            "/help",
        ):
            await self.update(cmd, ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertIn("Помощь", self.screen(ADMIN)["text"])
        self.assertEqual(self.one("SELECT count(*) FROM audit_events WHERE action='ticket_close'")[0], 1)
        await self.update("/admin", ADMIN)
        await self.update(self.button("team", ADMIN), ADMIN)
        self.assertEqual(self.button_named("➕ Добавить участника", ADMIN), ":rolepick")

    async def extra_dialog(self, student, number, moderator=ADMIN):
        await self.update("/ask", student)
        await self.update(f"Вопрос {number}", student)
        await self.update(self.button("send:", student), student)
        await self.flush()
        await self.update("/inbox", moderator)
        await self.update(self.button(f"thread:{number}", moderator), moderator)
        await self.update(self.button("respond:", moderator), moderator)
        await self.update(self.button("begin:", moderator), moderator)
        await self.flush()

    async def test_denied_navigation_never_leaves_invisible_live_input(self):
        await self.open_chat()
        for command in ("/team", "/stats", "/admin"):
            await self.update("/chat")
            await self.update(command)
            self.assertIn("Недостаточно прав", self.screen()["text"])
            self.assertEqual(self.one("SELECT state FROM people WHERE id=?", STUDENT)[0], "")
        await self.update("Это не ответ")
        self.assertIn("Проверьте вопрос", self.screen()["text"])
        self.assertFalse(
            self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%Это не ответ%'", ADMIN)
        )

    async def test_multiple_dialogs_never_route_by_first_match(self):
        await self.open_chat()
        await self.extra_dialog(33, 2)
        await self.update("/chat", ADMIN)
        self.assertIn("Открытые диалоги", self.screen(ADMIN)["text"])
        await self.update(self.button("dialog:1", ADMIN), ADMIN)
        await self.update(self.button("resume:1", ADMIN), ADMIN)
        await self.update("Первому", ADMIN)
        self.assertTrue(
            self.one("SELECT 1 FROM queue WHERE chat=? AND ticket=1 AND payload LIKE '%Первому%'", STUDENT)
        )
        await self.update(":resume:2", 33)
        await self.update("Из второго", 33)
        await self.flush()
        self.assertEqual(self.one("SELECT state FROM people WHERE id=?", ADMIN)[0], "live:1:0")
        await self.update("Чей ответ?", ADMIN)
        self.assertTrue(self.button("release:1", ADMIN))
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE payload LIKE '%Чей ответ?%' AND chat<>?", ADMIN))
        ref = self.one(
            "SELECT message FROM queue WHERE chat=? AND ticket=2 AND payload LIKE '%Из второго%'", ADMIN
        )[0]
        await self.update("Цитата из второго", ADMIN, ref=ref)
        self.assertIn("Не отправлено", self.screen(ADMIN)["text"])
        await self.update("/menu", ADMIN)
        await self.update("/end", ADMIN)
        self.assertIn("Какое обращение", self.screen(ADMIN)["text"])
        self.assertEqual(self.one("SELECT count(*) FROM dialogs")[0], 2)
        await self.update(":resume:2", ADMIN)
        await self.update("Второму", ADMIN)
        self.assertTrue(
            self.one("SELECT 1 FROM queue WHERE chat=33 AND ticket=2 AND payload LIKE '%Второму%'")
        )
        await self.update("/end", ADMIN)
        await self.update("/end", ADMIN)
        self.assertEqual(self.one("SELECT ticket FROM dialogs")[0], 1)
        await self.update(":resume:1", 33)
        self.assertFalse(self.one("SELECT 1 FROM people WHERE id=33 AND state LIKE 'live:%'"))
        await self.update("/inbox", 33)
        self.assertIn("Недостаточно прав", self.screen(33)["text"])

    async def test_upgrade_active_dialog_and_repeat_initialization(self):
        await self.open_chat()
        self.db.execute("DROP TABLE dialog_versions")
        self.db.execute("DROP TABLE dialogs")
        self.db.execute(
            "CREATE TABLE dialogs(ticket INTEGER PRIMARY KEY,student INTEGER UNIQUE,responder INTEGER UNIQUE)"
        )
        self.db.execute("INSERT INTO dialogs VALUES(1,?,?)", (STUDENT, ADMIN))
        for _ in range(2):
            initialize(self.db, 999, TEAM)
        self.assertEqual(tuple(self.one("SELECT * FROM dialogs")), (1, STUDENT, ADMIN))
        self.assertTrue(self.one("SELECT state FROM people WHERE id=?", ADMIN)[0].startswith("live:1:"))
        await self.extra_dialog(STUDENT, 2)
        self.assertEqual(self.one("SELECT count(*) FROM dialogs")[0], 2)
        self.assertFalse(self.one("PRAGMA foreign_key_check"))
        await self.update("/menu")
        self.assertTrue(self.button("chats"))
        await self.update(":end:1")
        self.assertEqual(self.one("SELECT ticket FROM dialogs")[0], 2)

    async def test_revoke_requeues_all_dialogs_and_invalidates_undo(self):
        await self.grant(33, Role.MODERATOR)
        for ticket in (1, 2, 3):
            await self.extra_dialog(40 + ticket, ticket, 33)
        await self.update("/end", 33)
        undo = self.button("undo:", 33)
        await self.update(":dialog:1", 33)
        queued = self.one("SELECT max(id) FROM queue WHERE chat=33 AND method='screen'")[0]
        await self.revoke(33)
        await self.update(undo, 33)
        await self.flush()
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(
            self.one("SELECT count(*) FROM cases WHERE status='open' AND assigned IS NULL")[0], 2
        )
        self.assertFalse(self.one("SELECT 1 FROM dialog_undo"))
        self.assertEqual(self.one("SELECT status FROM queue WHERE id=?", queued)[0], "skipped")

    async def test_native_video_notes_stickers_gif_and_live_photo(self):
        await self.open_chat()
        await self.update(":resume:1")
        await self.flush()
        self.api.sent.clear()
        note = {"file_id": "note", "file_unique_id": "n", "length": 240, "duration": 3}
        await self.update({"video_note": note})
        await self.update({"video_note": note}, ADMIN)
        await self.update(
            {
                "sticker": {
                    "file_id": "st",
                    "file_unique_id": "s",
                    "width": 512,
                    "height": 512,
                    "type": "regular",
                    "is_video": True,
                    "is_animated": False,
                    "emoji": "😀",
                }
            }
        )
        await self.update(
            {
                "animation": {
                    "file_id": "gif",
                    "file_unique_id": "g",
                    "duration": 5,
                    "width": 200,
                    "height": 100,
                },
                "document": DOC["document"],
                "caption": "Тест GIF",
                "has_media_spoiler": True,
            },
            ADMIN,
        )
        await self.update(
            {
                "live_photo": {
                    "file_id": "lp",
                    "file_unique_id": "l",
                    "duration": 2,
                    "width": 200,
                    "height": 200,
                },
                "photo": [{"file_id": "still", "file_unique_id": "p", "width": 200, "height": 200}],
            }
        )
        await self.flush()
        videos = self.api.calls("sendVideoNote")
        self.assertEqual([v["chat_id"] for v in videos], [ADMIN, STUDENT])
        self.assertEqual(videos[0]["video_note"], "note")
        self.assertNotIn("caption", videos[0])
        self.assertEqual(self.api.calls("sendSticker")[0]["sticker"], "st")
        self.assertNotIn("caption", self.api.calls("sendSticker")[0])
        self.assertTrue(self.api.calls("sendAnimation")[0]["has_spoiler"])
        self.assertEqual(self.api.calls("sendAnimation")[0]["caption"], "Тест GIF")
        self.assertFalse(self.api.calls("sendDocument"))
        self.assertEqual(self.api.calls("sendLivePhoto")[0]["photo"], "still")
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 4)
        self.assertEqual(self.one("SELECT content FROM files WHERE uid='n'")[0], b"pdf fixture")
        self.assertFalse(self.api.calls("sendMessage"))
        await self.update(":thread:1")
        self.assertIn("Видеокружок", self.screen()["text"])
        self.assertIn("Стикер", self.screen()["text"])

    async def test_dialog_native_contact_location_venue_poll_and_copy(self):
        await self.open_chat()
        await self.update(":resume:1")
        await self.flush()
        self.api.sent.clear()
        location = {"latitude": 55.6, "longitude": 37.6}
        await self.update({"location": {**location, "live_period": 600}})
        await self.update(
            {
                "location": location,
                "venue": {"title": "МИФИ", "address": "Каширское шоссе", "location": location},
            }
        )
        await self.update({"contact": {"phone_number": "+70000000000", "first_name": "Demo", "user_id": 12}})
        await self.update({"dice": {"emoji": "🎲", "value": 5}})
        poll = {
            "id": "p",
            "type": "regular",
            "question": "Встреча?",
            "options": [
                {"text": t, "persistent_id": str(i), "voter_count": 0} for i, t in enumerate(("Да", "Нет"))
            ],
            "is_closed": False,
            "is_anonymous": False,
            "total_voter_count": 0,
            "allows_multiple_answers": False,
            "allows_revoting": True,
            "members_only": False,
        }
        await self.update({"poll": poll})
        await self.update({"poll": dict(poll, type="quiz")})
        await self.flush()
        self.assertEqual(len(self.api.calls("sendLocation")), 1)
        self.assertNotIn("live_period", self.api.calls("sendLocation")[0])
        self.assertNotIn("user_id", self.api.calls("sendContact")[0])
        self.assertEqual(self.api.calls("sendVenue")[0]["title"], "МИФИ")
        self.assertEqual(self.api.calls("copyMessage")[0]["from_chat_id"], STUDENT)
        self.assertNotIn("snapshot", self.api.calls("copyMessage")[0])
        self.assertTrue(self.api.calls("sendPoll")[0]["is_anonymous"])
        self.assertIn("Викторина", self.api.calls("sendMessage")[0]["text"])

    async def test_video_note_draft_group_and_too_large_does_not_close_chat(self):
        note = {"file_id": "file", "file_unique_id": "x", "length": 200, "duration": 3}
        await self.update({"video_note": note})
        self.assertIn("Видеокружок", self.screen()["text"])
        await self.update(self.button("revise"))
        self.assertNotIn("подпись", str(self.screen()["reply_markup"]))
        await self.update(":write:1")
        await self.update(self.button("send:"))
        await self.flush()
        self.assertEqual(self.api.calls("sendVideoNote")[0]["chat_id"], TEAM)
        self.assertNotIn("caption", self.api.calls("sendVideoNote")[0])
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", ADMIN, TEAM, source=ref)
        await self.update("/chat", ADMIN)
        await self.update(self.button("begin", ADMIN), ADMIN)
        await self.update(":resume:1")
        await self.update({"video_note": dict(note, file_unique_id="huge", file_size=25 * 1024**2)})
        self.assertIn("больше 20 МБ", self.screen()["text"])
        await self.update("Всё ещё в чате")
        self.assertTrue(
            self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%Всё ещё в чате%'", ADMIN)
        )

    def scoped(self, chat):
        for method, params in reversed(self.api.sent):
            if method in ("setMyCommands", "deleteMyCommands") and params["scope"].get("chat_id") == chat:
                return [item["command"] for item in params.get("commands", [])]
        return None

    async def test_commands_by_role_and_default_scope(self):
        await self.update("/start")
        await self.update("/start", ADMIN)
        await self.menus.sync(self.api, now())
        self.assertEqual(
            self.scoped(None), ["menu", "help", "ask", "my", "week", "news", "subscriptions", "name"]
        )
        self.assertEqual(self.scoped(TEAM), ["inbox"])
        self.assertIsNone(self.scoped(STUDENT))
        self.assertEqual(self.scoped(ADMIN)[-4:], ["admin", "post", "drafts", "stats"])
        await self.update("/stats", ADMIN)
        self.assertIn("Статистика СНО", self.screen(ADMIN)["text"])
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        self.assertIn("Подписки", str(self.screen(ADMIN)))
        for command in ("/stats", "/drafts", "/post", "/admin"):
            await self.update(command)
            self.assertIn("главному администратору", self.screen()["text"])
        self.assertFalse(self.one("SELECT 1 FROM posts"))
        self.assertFalse(self.api.calls("sendMessage"))
        # Revoke the editor role between restarts.
        await CommandMenus(CommandScopes(self.db), TEAM, set()).sync(self.api, now())
        self.assertEqual(self.scoped(ADMIN), [])
        self.assertFalse(self.one("SELECT 1 FROM command_scopes"))

    async def test_commands_follow_both_sides_and_clear_after_finish(self):
        await self.open_chat()
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(STUDENT), ["chat", "end", "menu", "help"])
        self.assertEqual(self.scoped(ADMIN), ["end", "chat", "menu", "help", "team", "admin", "stats"])
        await self.update("/chat")
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(STUDENT), ["end", "chat", "menu", "help"])
        count = len(self.api.calls("setMyCommands"))
        await self.update("Реплика")
        await self.menus.sync(self.api, now())
        self.assertEqual(len(self.api.calls("setMyCommands")), count)
        await self.update("/pause", ADMIN)
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(ADMIN), ["chat", "end", "menu", "help", "team", "admin", "stats"])
        self.assertEqual(self.scoped(STUDENT), ["end", "chat", "menu", "help"])
        await self.menus.sync(self.api, now() + 1801)
        self.assertEqual(self.scoped(STUDENT), ["chat", "end", "menu", "help"])
        await self.update("/end")
        self.assertIn("закрыто", self.screen()["text"])
        await self.menus.sync(self.api, now() + 1802)
        self.assertEqual(self.scoped(STUDENT), [])
        self.assertIn("admin", self.scoped(ADMIN))
        self.assertNotIn("end", self.scoped(ADMIN))
        self.assertEqual(self.one("SELECT count(*) FROM entries")[0], 2)

    async def test_question_commands_preview_preserves_files_and_exits_without_sending(self):
        await self.update("/ask")
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(STUDENT), ["cancel", "menu", "help"])
        await self.update(DOC)
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(STUDENT), ["preview", "cancel", "menu", "help"])
        await self.update(":refile:1:1")
        await self.update("/preview")
        self.assertIn("project.pdf", self.screen()["text"])
        await self.update("/cancel")
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(STUDENT), [])
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=?", TEAM))
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE draft=1")[0], 1)
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 1)

    async def test_editor_commands_and_filtered_drafts(self):
        await self.update("/post", ADMIN)
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(ADMIN), ["drafts", "cancel", "menu", "help", "team", "admin", "stats"])
        await self.update("Черновик", ADMIN)
        await self.menus.sync(self.api, now())
        self.assertEqual(
            self.scoped(ADMIN), ["preview", "drafts", "cancel", "menu", "help", "team", "admin", "stats"]
        )
        await self.update("/preview", ADMIN)
        self.assertEqual(self.screen(ADMIN)["text"], "Черновик")
        await self.update(":post:1", ADMIN)
        await self.update(":text:1", ADMIN)
        await self.update("/preview", ADMIN)
        self.assertEqual(self.screen(ADMIN)["text"], "Черновик")
        await self.update(":aud:1:2", ADMIN)
        await self.update(":now:1", ADMIN)
        await self.update("/preview", ADMIN)
        await self.update(":publish:1:0", ADMIN)
        self.assertEqual(Publications(self.db).get(1).status, "draft")
        self.db.execute("""INSERT INTO posts(author,payload,status) VALUES
            (33,'{}','draft'),(22,'{}','sent'),(22,'{}','scheduled')""")
        await self.update("/drafts", ADMIN)
        links = [
            b["callback_data"]
            for row in self.screen(ADMIN)["reply_markup"]["inline_keyboard"]
            for b in row
            if b["callback_data"].startswith("post:")
        ]
        self.assertEqual(links, ["post:1"])
        await self.update(":post:1", ADMIN)
        await self.update("/cancel", ADMIN)
        await self.menus.sync(self.api, now())
        self.assertIn("admin", self.scoped(ADMIN))
        self.assertFalse(self.one("SELECT 1 FROM cases"))

    async def test_commands_retry_uses_latest_state_and_does_not_block_chat(self):
        await self.menus.sync(self.api, now())
        await self.update("Черновик")
        instant = now()
        self.api.failure = TelegramRetryAfter(SendMessage(chat_id=STUDENT, text="test"), "flood control", 12)
        await self.menus.sync(self.api, instant)
        self.api.failure = None
        await self.update("/cancel")
        await self.flush()
        self.assertTrue(self.api.calls("sendMessage"))
        await self.menus.sync(self.api, instant + 5)
        self.assertIsNone(self.scoped(STUDENT))
        self.assertGreaterEqual(self.menus.throttled_until, instant + 12)
        self.menus = CommandMenus(CommandScopes(self.db), TEAM, {ADMIN})
        self.assertGreaterEqual(self.menus.throttled_until, instant + 12)
        await self.menus.sync(self.api, self.menus.throttled_until)
        self.assertEqual(self.scoped(STUDENT), [])
        self.assertFalse(self.one("SELECT 1 FROM command_scopes"))

    def append_entries(self, first, last, length=230):
        with transaction(self.db):
            self.db.executemany(
                """INSERT INTO entries(ticket,author,side,payload,created,draft)
                VALUES (1,?,'team',?,?,0)""",
                [
                    (ADMIN, json.dumps({"text": f"№{i} " + "x" * length}), now())
                    for i in range(first, last + 1)
                ],
            )

    async def ticket_with_history(self, count):
        await self.update("Первый вопрос")
        await self.update(self.button("send:"))
        await self.flush()
        self.append_entries(2, count)
        self.api.sent.clear()

    async def test_history_thousand_entries_arrows_detail_new_messages_and_old_callback(self):
        await self.ticket_with_history(1000)
        await self.update(":thread:1")
        self.assertIn("100/100", str(self.screen()))
        self.assertIn("№1000 ", self.screen()["text"])
        self.assertNotIn("№990 ", self.screen()["text"])
        await self.update(self.button("page:1:99"))
        self.assertIn("99/100", str(self.screen()))
        self.assertIn("№981 ", self.screen()["text"])
        self.assertLess(len(self.screen()["text"]), 4096)
        await self.update(self.button("entry:1:982"))
        self.assertEqual(self.screen()["text"], "№982 " + "x" * 230)
        self.append_entries(1001, 1001)
        await self.update(self.button("page:"))
        self.assertIn("99/101", str(self.screen()))
        await self.update(self.button("page:1:100"))
        await self.update(self.button("page:1:1"))
        self.assertIn("Первый вопрос", self.screen()["text"])
        self.assertNotIn("page:1:0", str(self.screen()))
        await self.update(self.button("thread:"))
        self.assertIn("101/101", str(self.screen()))
        await self.update(":thread:1:991")
        self.assertIn("99/101", str(self.screen()))
        await self.update(":page:1:99999999999999")
        self.assertIn("недоступно", self.api.calls("answerCallbackQuery")[-1]["text"])

    async def test_group_history_opens_in_private_for_each_moderator(self):
        await self.ticket_with_history(25)
        await self.grant(33, Role.MODERATOR)
        await self.flush()
        self.api.sent.clear()
        card = Outbox(self.db).card(TEAM, 1)
        for action in (":thread:1", ":page:1:2", ":entry:1:13", ":export:1"):
            await self.update(action, ADMIN, TEAM, source=card)
            self.assertEqual(
                self.api.calls("answerCallbackQuery")[-1]["url"], "https://t.me/demo?start=history_1"
            )
        await self.update("/start history_1", ADMIN)
        await self.update(self.button("page:1:2", ADMIN), ADMIN)
        await self.update("/start history_1", 33)
        self.assertIn("2/3", str(self.screen(ADMIN)))
        self.assertIn("3/3", str(self.screen(33)))
        await self.flush()
        await self.update(self.button("entry:1:13", ADMIN), ADMIN)
        await self.flush()
        await self.update(self.button("page:1:2", ADMIN), ADMIN)
        await self.flush()
        self.assertTrue(self.api.calls("editMessageText"))
        self.assertTrue(all(message.get("chat_id") != TEAM for _, message in self.api.sent))
        self.assertEqual(Outbox(self.db).card(TEAM, 1), card)

    async def test_history_attachment_and_delivery_failure_stay_private(self):
        await self.update(DOC)
        await self.update(self.button("send:"))
        self.append_entries(2, 13)
        await self.flush()
        await self.update("/start history_1", ADMIN)
        await self.update(":page:1:1", ADMIN)
        await self.update(self.button("entry:", ADMIN), ADMIN)
        self.assertEqual(self.screen(ADMIN)["document"], "file1")
        await self.update(self.button("page:", ADMIN), ADMIN)
        self.assertIn("1/2", str(self.screen(ADMIN)))
        await self.flush()
        await self.update(":entry:1:1", ADMIN)
        self.api.failure = TelegramBadRequest(SendMessage(chat_id=ADMIN, text="x"), "file unavailable")
        await self.flush()
        self.assertFalse(
            self.one("SELECT 1 FROM queue WHERE status='ready' AND chat IN (?,?)", STUDENT, TEAM)
        )
        self.assertTrue(
            self.one(
                "SELECT 1 FROM queue WHERE payload LIKE '%Не удалось показать историю%' AND chat=?", ADMIN
            )
        )
        self.assertFalse(Outbox(self.db).failed(1, TEAM))

    async def test_history_export_escapes_text_private_data_and_excludes_drafts(self):
        await self.update("/name")
        await self.update("<i>Имя</i>")
        await self.update("<script>alert('hi')</script>\n" + "я" * 3900 + "Конец")
        await self.update(DOC)
        await self.update(self.button("send:"))
        await self.flush()
        self.append_entries(3, 12)
        for side in ("student", "team", "held"):
            self.db.execute(
                """INSERT INTO entries(ticket,author,side,payload,created)
                VALUES (1,?,?,?,?)""",
                (ADMIN, side, json.dumps({"text": "SECRET-" + side}), now()),
            )
        await self.update(":thread:1")
        await self.update(self.button("export:"))
        await self.update(":export:1")
        self.append_entries(16, 16)
        await self.flush()
        self.assertEqual(len(self.api.documents), 1)
        chat, name, html = self.api.documents[0]
        self.assertEqual((chat, name), (STUDENT, "sno-1.html"))
        self.assertEqual(html.count("<article "), 12)
        for value in (
            "&lt;script&gt;",
            "&lt;i&gt;Имя&lt;/i&gt;",
            "я" * 3900 + "Конец",
            "project.pdf",
            "11 Б",
            "Моя работа",
            'href="#msg-12"',
            "МСК",
        ):
            self.assertIn(value, html)
        for value in ("SECRET-", "<script", "<i>Имя", "file1", "uid1", "pdf fixture", "№16 "):
            self.assertNotIn(value, html)
        await self.update("/start history_1", ADMIN)
        await self.update(self.button("export:", ADMIN), ADMIN)
        await self.flush()
        self.assertEqual(self.api.documents[1][0], ADMIN)

    async def test_reports_export_all_formats_with_permissions_and_safe_cells(self):
        await self.update("/name")
        await self.update("=1+1 <i>Имя</i>")
        await self.update("SECRET-QUESTION")
        await self.update(self.button("send:"))
        await self.flush()
        await self.grant(33, Role.ANALYST)
        await self.grant(44, Role.AUDITOR)

        await self.update("/stats", 33)
        await self.update(self.button("reportsections:", 33), 33)
        self.assertNotIn("reportaudit:", str(self.screen(33)))
        await self.update(":reportfile:63", 33)
        self.assert_denied()
        await self.update(self.button_named("Отмена", 33), 33)
        await self.update(self.button_named("HTML", 33), 33)
        await self.flush()
        viewer, name, html = self.api.documents[-1]
        self.assertEqual(viewer, 33)
        self.assertTrue(name.endswith(".html"))
        self.assertIn("Обращения по темам", html)
        self.assertNotIn("SECRET-QUESTION", html)
        self.assertNotIn("Имя", html)

        await self.update("/stats", 44)
        await self.update(self.button_named("HTML", 44), 44)
        await self.flush()
        _, _, html = self.api.documents[-1]
        self.assertIn("&lt;i&gt;Имя&lt;/i&gt;", html)
        self.assertNotIn("SECRET-QUESTION", html)
        await self.update(self.button_named("Excel", 44), 44)
        await self.flush()
        viewer, name, data = self.api.documents[-1]
        self.assertEqual(viewer, 44)
        self.assertTrue(name.endswith(".xlsx"))
        with ZipFile(io.BytesIO(data)) as book:
            self.assertIn("Детали обращений", book.read("xl/workbook.xml").decode())
            self.assertIn("=1+1", book.read("xl/sharedStrings.xml").decode())
            self.assertFalse(
                any(
                    b"<f>" in book.read(item)
                    for item in book.namelist()
                    if item.startswith("xl/worksheets/sheet")
                )
            )
        await self.update(self.button_named("CSV", 44), 44)
        await self.flush()
        _, name, data = self.api.documents[-1]
        self.assertTrue(name.endswith(".zip"))
        with ZipFile(io.BytesIO(data)) as archive:
            details = next(item for item in archive.namelist() if "Детали обращений" in item)
            self.assertIn("'=1+1", archive.read(details).decode("utf-8-sig"))

        await self.update(self.button("reportsections:", 44), 44)
        await self.update(self.button_named("Аудит · отдельно", 44), 44)
        await self.update(self.button_named("CSV", 44), 44)
        await self.flush()
        viewer, name, data = self.api.documents[-1]
        self.assertEqual(viewer, 44)
        self.assertTrue(name.endswith(".csv"))
        self.assertIn("Отказ в доступе", data)
        self.assertIn("Изменение ролей", data)
        self.assertTrue(self.api.calls("sendDocument")[-1]["protect_content"])
        self.assertEqual(self.one("SELECT count(*) FROM audit_events WHERE action='report_delivery'")[0], 5)

    async def test_audit_role_revocation_skips_pending_export_and_is_owner_managed(self):
        await self.grant(33, Role.ADMIN)
        await self.grant(44, Role.AUDITOR, Role.ANALYST)
        await self.update(":report:6", 33)
        self.assert_denied()
        await self.update(":links:64", 33)
        self.assert_denied()
        await self.update(":reportfile:63", 44)
        await self.revoke(44)
        await self.flush()
        self.assertEqual(self.one("SELECT status FROM queue WHERE method='report'")[0], "skipped")
        self.assertEqual(
            self.one("SELECT outcome FROM audit_events WHERE action='report_delivery'")[0], "denied"
        )
        self.assertFalse(self.api.documents)

    async def test_report_period_marks_selection_and_survives_section_changes_and_cancel(self):
        await self.update("/stats", ADMIN)
        rows = self.screen(ADMIN)["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(rows), 4)
        self.assertEqual([button["text"] for button in rows[0]], ["✓ 7 дней", "30 дней", "Свой период"])
        await self.update(self.button_named("30 дней", ADMIN), ADMIN)
        month = Period.recent(30, now())
        self.assertIn(month.label, self.screen(ADMIN)["text"])
        self.assertIn("✓ 30 дней", str(self.screen(ADMIN)))
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        self.assertIn("5 из 5", self.screen(ADMIN)["text"])
        await self.update(self.button_named("Аудит · отдельно", ADMIN), ADMIN)
        self.assertIn("Статистика СНО · Аудит", self.screen(ADMIN)["text"])
        self.assertIn("✓ 30 дней", str(self.screen(ADMIN)))
        await self.update(self.button("reportdate:", ADMIN), ADMIN)
        self.assertIn("ДД.ММ.ГГГГ — ДД.ММ.ГГГГ", self.screen(ADMIN)["text"])
        await self.update("ошибка", ADMIN)
        self.assertIn("Проверьте даты", self.screen(ADMIN)["text"])
        await self.update(self.button_named("Отмена", ADMIN), ADMIN)
        self.assertIn("✓ 30 дней", str(self.screen(ADMIN)))
        await self.update(self.button("reportdate:", ADMIN), ADMIN)
        custom = Period.recent(3, now())
        await self.update(custom.label, ADMIN)
        self.assertIn("✓ Свой период", str(self.screen(ADMIN)))
        self.assertIn(custom.label, self.screen(ADMIN)["text"])
        await self.update(self.button_named("‹ К статистике", ADMIN), ADMIN)
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        await self.update(self.button_named("Снять все", ADMIN), ADMIN)
        await self.update(self.button_named("Обращения", ADMIN), ADMIN)
        await self.update(self.button_named("Готово (1)", ADMIN), ADMIN)
        self.assertIn("✓ Свой период", str(self.screen(ADMIN)))
        await self.update(self.button_named("HTML", ADMIN), ADMIN)
        payload = self.one("SELECT payload FROM queue WHERE method='report'")[0]
        self.assertEqual(json.loads(payload), {"scope": 1, "period": custom.code, "format": 1})

    async def test_report_multiselect_is_atomic_and_exports_only_chosen_sections(self):
        await self.update("/stats", ADMIN)
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        await self.update(self.button_named("Снять все", ADMIN), ADMIN)
        self.assertIn("0 из 5", self.screen(ADMIN)["text"])
        self.assertNotIn("reportdone:", str(self.screen(ADMIN)))
        tickets = self.button_named("Обращения", ADMIN)
        posts = self.button_named("Рассылки", ADMIN)
        await self.update(tickets, ADMIN)
        await self.update(posts, ADMIN)
        self.assertIn("✓ Обращения", str(self.screen(ADMIN)))
        self.assertIn("✓ Рассылки", str(self.screen(ADMIN)))
        apply = self.button_named("Готово (2)", ADMIN)
        await self.update(apply, ADMIN)
        self.assertIn("Разделы (2) · Обращения, Рассылки", self.screen(ADMIN)["text"])
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        await self.update(self.button_named("Все разделы", ADMIN), ADMIN)
        await self.update(self.button_named("Отмена", ADMIN), ADMIN)
        self.assertIn("Разделы (2) · Обращения, Рассылки", self.screen(ADMIN)["text"])
        await self.update(apply, ADMIN)
        self.assertIn("недоступно", self.api.calls("answerCallbackQuery")[-1]["text"])
        await self.update(self.button("reportsections:", ADMIN), ADMIN)
        await self.update(self.button_named("Аудит · отдельно", ADMIN), ADMIN)
        await self.update(self.button_named("30 дней", ADMIN), ADMIN)
        await self.update(self.button_named("‹ К статистике", ADMIN), ADMIN)
        self.assertIn("✓ 30 дней", str(self.screen(ADMIN)))
        self.assertIn("Разделы (2) · Обращения, Рассылки", self.screen(ADMIN)["text"])

        # A mixed audit + ordinary mask is rejected even when sent directly.
        await self.update(":reportfile:1331", ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE method='report'"))
        for kind in ("HTML", "Excel", "CSV"):
            await self.update(self.button_named(kind, ADMIN), ADMIN)
            await self.flush()
        html, workbook, csv = self.api.documents[-3:]
        self.assertTrue(html[1].startswith("sno-tickets-posts-"))
        self.assertIn("Обращения по темам", html[2])
        self.assertIn("Рассылки", html[2])
        self.assertNotIn("Журнал безопасности", html[2])
        self.assertNotIn("Подписчики по темам", html[2])
        with ZipFile(io.BytesIO(workbook[2])) as book:
            sheets = book.read("xl/workbook.xml").decode()
            self.assertIn("Рассылки", sheets)
            self.assertNotIn("Подписчики по темам", sheets)
        with ZipFile(io.BytesIO(csv[2])) as archive:
            self.assertTrue(any("Рассылки" in name for name in archive.namelist()))
            self.assertFalse(any("Подписчики" in name or "Журнал" in name for name in archive.namelist()))
        # A report queued by the previous version still has a single section ID.
        Outbox(self.db).report(ADMIN, {"section": 4, "period": Period.recent(7, now()).code, "format": 3})
        await self.flush()
        self.assertTrue(self.api.documents[-1][1].startswith("sno-posts-"))
        self.assertTrue(self.api.documents[-1][1].endswith(".csv"))

    async def test_audit_preserves_anonymous_author_when_they_end_the_dialog(self):
        await self.update("/start")
        await self.update(":hidename")
        await self.open_chat()
        await self.update(":export:1")
        await self.update("/menu")
        await self.update(self.button("end:1:"))
        self.assertEqual(tuple(self.one("SELECT alias,status FROM cases")), ("", "closed"))
        row = self.one("SELECT actor,detail FROM audit_events WHERE action='ticket_close' AND target=1")
        self.assertEqual(tuple(row), (None, "Автор обращения"))
        self.assertFalse(self.one("SELECT 1 FROM audit_events WHERE actor=? AND target=1", STUDENT))

    async def test_history_callbacks_enforce_access_and_draft_visibility(self):
        await self.ticket_with_history(2)
        await self.update(":write:1")
        await self.update("Не отправлено")
        await self.flush()
        await self.update("/start history_1", 33)
        self.assertIn("Недостаточно прав", self.screen(33)["text"])
        last = self.one("SELECT max(id) FROM queue")[0]
        for action in (":page:1:1", ":entry:1:2", ":export:1", ":thread:1"):
            await self.update(action, 33)
            await self.update(action, ADMIN, -987)
        await self.update(":entry:1:3", ADMIN)
        await self.update(":part:1:3", ADMIN, TEAM)
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE id>?", last))

    async def test_queued_history_respects_revocation_and_skips_old_group_jobs(self):
        await self.ticket_with_history(2)
        await self.grant(33, Role.MODERATOR)
        await self.update("/start history_1", 33)
        await self.update(":export:1", 33)
        await self.revoke(33)
        outbox = Outbox(self.db)
        outbox.enqueue(TEAM, "history", {"text": "Переписка"}, ticket=1)
        outbox.enqueue(TEAM, "attachment", {"document": "file1"}, ticket=1)
        outbox.export(TEAM, 1, 2)
        await self.flush()
        self.assertFalse(self.api.documents)
        self.assertFalse(any(message.get("chat_id") == TEAM for _, message in self.api.sent))
        to_former_moderator = [
            message["text"] for message in self.api.calls("sendMessage") if message["chat_id"] == 33
        ]
        self.assertEqual(to_former_moderator, ["Ваши права в СНО изменились. Сейчас · Пользователь."])
        self.assertEqual(
            self.one("SELECT count(*) FROM queue WHERE chat IN (?,?) AND status='skipped'", 33, TEAM)[0], 5
        )
        await self.update(":page:1:1", 33)
        self.assert_denied()
        await self.update("/start history_1")
        self.assertIn("Первый вопрос", self.screen()["text"])

    async def test_export_resumable_parts(self):
        await self.ticket_with_history(3)
        await self.update(":export:1")
        with patch("sno.export.history.PART_BYTES", 100):
            for _ in range(3):
                await self.flush()
        self.assertEqual([x[1] for x in self.api.documents], [f"sno-1-{i:03}.html" for i in range(1, 4)])
        for expected, (_, _, html) in zip(["Первый вопрос", "№2 ", "№3 "], self.api.documents, strict=True):
            self.assertEqual(html.count("<article "), 1)
            self.assertIn(expected, html)
            self.assertTrue(html.strip().endswith("</html>"))
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE status='ready'"))

    async def test_deployed_owner_sees_team_revision_and_pending_backup(self):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('backup','0')")
        with patch.dict("os.environ", SNO_VERSION="0123456789abcdef"):
            await self.update("/admin", ADMIN)
            panel = self.screen(ADMIN)["text"]
            self.assertIn("Последний снимок — готовится", panel)
            self.assertNotIn("1970", panel)
            self.assertIn("Версия · 01234567", panel)
            self.assertEqual(self.button("team", ADMIN), ":team")
            await self.update("/admin")
            self.assertNotIn("01234567", self.screen()["text"])

    async def test_storage_alert_once_recovery_and_admin_dashboard(self):
        await self.ticket_with_history(3)
        actual = measure(self.db)
        self.assertGreater(actual.database, 0)
        self.assertGreater(actual.free, 0)
        low = Storage(2 * GIB, GIB)
        good = Storage(4 * GIB, GIB)
        check_storage(self.db, {ADMIN}, good)
        check_storage(self.db, {ADMIN}, low)
        initialize(self.db, 999, TEAM)
        check_storage(self.db, {ADMIN}, low)
        check_storage(self.db, {ADMIN}, Storage(3 * GIB, GIB))
        self.assertEqual(setting(self.db, "disk_low"), "1")
        check_storage(self.db, {ADMIN}, good)
        check_storage(self.db, {ADMIN}, good)
        await self.flush()
        self.assertEqual([c["chat_id"] for c in self.api.calls("sendMessage")], [ADMIN, ADMIN])
        self.assertEqual(self.one("SELECT count(*) FROM entries")[0], 3)
        await self.update("/admin", ADMIN)
        self.assertIn("Свободно", self.screen(ADMIN)["text"])

    async def test_late_confirmation_keeps_pages_and_pending_export_stable(self):
        await self.ticket_with_history(9)
        card = Outbox(self.db).card(TEAM, 1)
        await self.update("Отложенный ответ", ADMIN, TEAM, ref=card)
        self.append_entries(11, 11)
        await self.update(":export:1")
        await self.update(":answer:10", ADMIN, TEAM)
        await self.flush()
        self.assertNotIn("Отложенный ответ", self.api.documents[0][2])
        await self.update(":thread:1")
        self.assertIn("Отложенный ответ", self.screen()["text"])
        self.assertIn("2/2", str(self.screen()))
        await self.update(":page:1:1")
        self.assertIn("№11 ", self.screen()["text"])

    async def test_existing_history_migration_and_reopening(self):
        await self.ticket_with_history(15)
        self.db.executescript("""
            DROP TRIGGER history_confirm;
            DROP TRIGGER history_record;
            DROP TABLE history_positions;
            DELETE FROM meta WHERE key='history_index';
        """)
        initialize(self.db, 999, TEAM)
        initialize(self.db, 999, TEAM)
        self.assertEqual(self.one("SELECT count(*) FROM history_positions")[0], 15)
        await self.update(":thread:1")
        self.assertIn("№15 ", self.screen()["text"])
        self.assertIn("2/2", str(self.screen()))

    def versions(self):
        admins = {ADMIN}
        self.receiver = VersionedReceiver(self.db, TEAM, admins, "demo", self.directory, ADMIN)
        self.menus = CommandMenus(CommandScopes(self.db), TEAM, admins, ADMIN)
        return self.receiver.migration

    async def register_legacy(self):
        await self.update("/start")
        await self.update("Фамилия Имя")
        await self.update(":change_name")
        await self.update("Иванов Иван Иванович")
        await self.update(":reg_successful")

    async def test_old_default_registration_restart_and_owner_only(self):
        self.versions()
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(ADMIN), ["start", "help", "migrate"])
        self.assertEqual(self.scoped(None), ["start", "help"])
        await self.register_legacy()
        await self.update("/toggle_it")
        await self.update("/migrate")
        await self.update("/migrate", ADMIN, TEAM)
        await self.update("/migrate@other", ADMIN)
        await self.update("/reg_33", ADMIN)
        await self.update("/migrate", 33)
        self.assertFalse(setting(self.db, "migration"))
        await self.flush()
        self.assertIn("Введите ФИО", self.api.calls("sendMessage")[0]["text"])
        self.assertIn("Настройка рассылки", str(self.api.calls("sendMessage")))
        records = json.loads((self.directory / "db_test/usercoll.json").read_text())
        person = next(row for row in records.values() if row["id"] == STUDENT)
        self.assertEqual(person["name"], "Иванов Иван Иванович")
        self.assertTrue(person["maths"])
        self.assertFalse(person["it"])
        self.assertNotIn("clubs", person)
        migration = self.versions()
        await self.update("/start")
        await self.update("/migrate@demo", ADMIN)
        await self.update("/migrate", ADMIN)
        self.assertEqual(setting(self.db, "migration"), "running")
        await migration.transfer()
        await self.menus.sync(self.api, now())
        self.assertIn("admin", self.scoped(ADMIN))
        self.assertNotIn("migrate", self.scoped(ADMIN))
        self.assertIn("admin", self.scoped(33))
        self.assertTrue(migrated(self.db))
        self.assertEqual(self.receiver.directory.member(33).roles, Role.EDITOR | Role.MODERATOR)
        (self.directory / "db_test/usercoll.json").write_text("bad json")
        self.assertIsNone(self.versions())
        self.assertEqual(self.receiver.directory.member(33).roles, Role.EDITOR | Role.MODERATOR)
        await self.update("/start")
        self.assertTrue(self.button("mine"))
        await self.update(self.button("account"))
        self.assertIn("Иванов Иван Иванович", self.screen()["text"])
        await self.update("/migrate", ADMIN)
        self.assertTrue(migrated(self.db))
        self.assertEqual(self.one("SELECT count(*) FROM people")[0], 3)

    async def test_legacy_inherited_empty_editor_never_swallows_questions(self):
        store = self.versions().source
        with store.change():
            store.users[ADMIN].update(name="Редактор", status=["alert_creator", 100, None, [], None, []])
        store = self.versions().source
        photo = {"photo": [{"file_id": "pic", "file_unique_id": "u", "width": 10, "height": 10}]}
        for value in (photo, "ку", DOC):
            await self.update(value, ADMIN)
            self.assertIn("/start", self.screen(ADMIN)["text"])
            self.assertIn("не отправлено", self.screen(ADMIN)["text"])
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=?", TEAM))
        self.assertFalse(self.one("SELECT 1 FROM files"))
        await self.update("/start", ADMIN)
        self.assertNotIn("status", store.users[ADMIN])
        self.assertNotIn("_paused_alert", store.users[ADMIN])
        self.versions()
        await self.update("ку", ADMIN)
        await self.flush()
        cards = [c for c in self.api.calls("sendMessage") if c["chat_id"] == TEAM]
        self.assertEqual(len(cards), 1)
        self.assertIn("Пользователь: Редактор", cards[0]["text"])
        self.assertIn("Текст обращения: ку", cards[0]["text"])

    async def test_legacy_start_preserves_draft_across_restart_and_migration(self):
        self.versions()
        await self.register_legacy()
        await self.update(f"/reg_{STUDENT}", ADMIN)
        for step in ("/new_salert", ":salert_creators change_text", "Черновик", "/start"):
            await self.update(step)
        migration = self.versions()
        await self.update(":reset_status")
        await self.update("Отдельный вопрос")
        await self.update("/new_alert")
        self.assertIn("Черновик", self.screen()["text"])
        self.assertIn("по таймеру", self.screen()["text"])
        await self.update(":salert_creators change_photo")
        await self.update("не фото")
        self.assertIn("ждёт фото", self.screen()["text"])
        await self.update(":leave_editor")
        self.assertNotIn("status", migration.source.users[STUDENT])
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertIn("Черновик", self.one("SELECT payload FROM posts WHERE status='draft'")[0])
        cards = [row[0] for row in self.db.execute("SELECT payload FROM queue WHERE chat=?", (TEAM,))]
        self.assertEqual(len(cards), 1)
        self.assertIn("Отдельный вопрос", cards[0])
        self.assertNotIn("Черновик", cards[0])

    async def test_legacy_media_requires_private_confirmation_once(self):
        self.versions()
        await self.register_legacy()
        image = {"file_id": "pic", "file_unique_id": "u", "width": 10, "height": 10}
        photo = {"photo": [image], "caption": "Фото"}
        gif = {
            "animation": {**image, "file_id": "gif", "file_unique_id": "a", "duration": 3},
            "document": DOC["document"],
            "caption": "GIF",
        }
        sticker = {
            "sticker": {
                **image,
                "file_id": "st",
                "file_unique_id": "s",
                "type": "regular",
                "is_video": False,
                "is_animated": False,
            }
        }
        for value in (photo, gif, sticker, photo):
            await self.update(value)
        first = self.seq - 3
        self.versions()
        await self.update(f":media:send:{first}", ADMIN)
        await self.update(f":media:cancel:{first + 3}")
        await self.update(f":media:send:{first + 3}")
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        self.assertFalse(self.one("SELECT 1 FROM files"))
        for i in range(first, first + 3):
            await self.update(f":media:send:{i}")
            await self.update(f":media:send:{i}")
        await self.flush()
        self.assertEqual(self.one("SELECT count(*) FROM entries WHERE file IS NOT NULL")[0], 3)
        for method in ("sendPhoto", "sendAnimation", "sendSticker"):
            self.assertEqual([x["chat_id"] for x in self.api.calls(method)], [TEAM])
        self.assertIn("Фото", self.api.calls("sendPhoto")[0]["caption"])
        self.assertIn("GIF", self.api.calls("sendAnimation")[0]["caption"])

    async def test_legacy_questions_documents_and_replies_survive_migration(self):
        await self.ticket_with_history(2)
        migration = self.versions()
        await self.register_legacy()
        await self.update("Старый вопрос")
        await self.flush()
        group = [item for item in self.api.calls("sendMessage") if item["chat_id"] == TEAM]
        self.assertEqual(len(group), 1)
        self.assertIn("#вопрос №2", group[0]["text"])
        self.assertIn("https://t.me/demo?start=11_2", str(group[0]))
        await self.update("/start 11_2", ADMIN)
        await self.update("Ответ", ADMIN)
        await self.update(":send_anonymously", ADMIN)
        await self.update(DOC)
        await self.flush()
        self.assertTrue(self.one("SELECT 1 FROM entries WHERE ticket=2 AND side='team'"))
        self.assertEqual(self.one("SELECT count(*) FROM files")[0], 1)
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        await self.update(":thread:2")
        self.assertIn("Старый вопрос", self.screen()["text"])
        self.assertIn("Ответ", self.screen()["text"])
        await self.update(":thread:3")
        self.assertIn("project.pdf", self.screen()["text"])
        self.assertEqual(self.one("SELECT count(*) FROM cases")[0], 3)

    async def test_migration_handles_writes_during_background_import(self):
        migration = self.versions()
        await self.register_legacy()
        await self.update("/migrate", ADMIN)
        started = threading.Event()
        resume = threading.Event()

        def paused(snapshot, owner):
            started.set()
            resume.wait(5)
            return prepare(snapshot, owner)

        with patch("sno.legacy.migration.prepare", side_effect=paused) as worker:
            task = asyncio.create_task(migration.run(asyncio.Event()))
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            try:
                await self.update("/toggle_maths")
                await self.update("/start", 55)
                await self.update("Новый пользователь", 55)
                await self.update(":reg_successful", 55)
                self.assertFalse(migrated(self.db))
                self.assertFalse(self.one("SELECT 1 FROM people WHERE id=55"))
            finally:
                resume.set()
            await asyncio.wait_for(task, 5)
            self.assertEqual(worker.call_count, 2)
        self.assertEqual(self.one("SELECT alias FROM people WHERE id=55")[0], "Новый пользователь")
        self.assertFalse(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=7", STUDENT))
        self.assertTrue(self.one("SELECT 1 FROM subscriptions WHERE person=55 AND topic=7"))

    async def test_migration_rolls_back_retries_and_resumes(self):
        self.versions()
        await self.register_legacy()
        await self.update("/set_history Неделя", ADMIN)
        await self.update("/migrate", ADMIN)
        migration = self.versions()
        self.assertTrue(migration.wake.is_set())
        self.db.execute("""CREATE TRIGGER stop_import BEFORE INSERT ON posts
                            BEGIN SELECT raise(ABORT,'simulated disk error'); END""")
        stop = asyncio.Event()
        worker = asyncio.create_task(migration.run(stop))
        for _ in range(200):
            if setting(self.db, "migration") == "failed":
                break
            await asyncio.sleep(0.01)
        stop.set()
        migration.wake.set()
        await asyncio.wait_for(worker, 3)
        self.assertEqual(setting(self.db, "migration"), "failed")
        self.assertEqual(self.one("SELECT count(*) FROM people")[0], 0)
        await self.update("Мероприятия недели")
        self.assertIn("Неделя", self.one("SELECT payload FROM queue ORDER BY id DESC")[0])
        self.db.execute("DROP TRIGGER stop_import")
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        await migration.transfer()
        self.assertTrue(migrated(self.db))
        self.assertEqual(self.one("SELECT count(*) FROM posts")[0], 1)
        await self.update("/week")
        self.assertEqual(self.screen()["text"], "Неделя")

    async def test_legacy_posts_timers_drafts_and_existing_subscriptions(self):
        self.existing_users_without_subscriptions(STUDENT)
        await self.update(":toggle:1")
        migration = self.versions()
        await self.register_legacy()
        for step in (
            "/new_alert",
            ":alert_creator change_text",
            "Научная школа",
            ":alert_creator add_button",
            "Регистрация",
            "https://example.org",
            ":alert_creator main",
            ":alert_creator preview",
            ":alert_creator alert_stage1",
            ":alert_creator toggle?tag=maths",
            ":alert_creator toggle?tag=it",
            ":alert_creator alert_final",
        ):
            await self.update(step, ADMIN)
        self.assertEqual(len(migration.source.postcoll), 2)
        self.assertEqual(
            self.one("SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%Научная школа%'", STUDENT)[
                0
            ],
            1,
        )
        for step in (
            "/new_salert",
            ":salert_creators change_text",
            "По таймеру",
            ":salert_creators change_time",
            "30.12.2099 18:00",
            ":salerts set job name",
            "Напоминание",
            ":salert planning add",
            "/new_alert",
            ":alert_creator change_text",
            "Не опубликовано",
        ):
            await self.update(step, ADMIN)
        self.assertEqual(len(migration.source.salerts), 1)
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertEqual(
            dict(self.db.execute("SELECT status,count(*) FROM posts GROUP BY status")),
            {"draft": 1, "scheduled": 1, "sent": 1},
        )
        pub = Publications(self.db)
        self.assertEqual(pub.feed()[0].links[0].label, "Регистрация")
        self.assertEqual(len(pub.feed()[0].topics), 2)
        self.assertTrue(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=1", STUDENT))
        self.assertFalse(
            self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%По таймеру%'", STUDENT)
        )
        with transaction(self.db):
            publish_due(pub, Outbox(self.db), 4200000000)
            publish_due(pub, Outbox(self.db), 4200000000)
        self.assertEqual(
            self.one("SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%По таймеру%'", STUDENT)[0], 1
        )

    async def test_json_backup_and_timer_race(self):
        migration = self.versions()
        await self.register_legacy()
        with migration.source.change():
            migration.source.salerts["job"] = {
                "time": "01.01.2010 12:00",
                "text": "Старый таймер",
                "buttons": [],
            }
        await self.update("/migrate", ADMIN)
        scheduled(migration.source, now())
        scheduled(migration.source, now())
        archive = backup(self.directory)
        dest = self.directory / "other"
        db = connect(restore(archive, dest))
        self.addCleanup(db.close)
        other = VersionedReceiver(db, TEAM, {ADMIN}, "demo", dest, ADMIN)
        self.assertTrue((dest / "db_test/usercoll.json").exists())
        self.assertEqual(other.migration.source.users[STUDENT]["name"], "Иванов Иван Иванович")
        await other.migration.transfer()
        self.assertTrue(migrated(db))
        self.assertFalse(db.execute("SELECT 1 FROM posts WHERE status='scheduled'").fetchone())
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%Старый таймер%'", (STUDENT,)
            ).fetchone()[0],
            1,
        )

    async def test_real_json_layout_and_explicit_opt_out(self):
        self.existing_users_without_subscriptions(STUDENT)
        await self.update(":toggle:9")
        folder = self.directory / "db_test"
        folder.mkdir()
        original = {
            "serial": {"id": -1, "content": 499},
            "weekly": {"id": -2, "text": "<b>Недельная афиша</b>"},
            "JWG3": {
                "id": STUDENT,
                "name": "Иван Петров",
                "it": False,
                "clubs": True,
                "profile_extra": "kept",
            },
            "LHZ8": {"id": 33, "access_level": 1, "name": "Редактор"},
        }
        (folder / "usercoll.json").write_text(json.dumps(original))
        (folder / "postcoll.json").write_text(
            json.dumps({"abc": {"tag": "it", "text": "Анонс", "keyboard": [], "photo": None}})
        )
        (folder / "salerts.json").write_text("{}")
        migration = self.versions()
        await self.update("/start")
        await self.update("Вопрос из JSON")
        self.assertEqual(self.one("SELECT id FROM cases")[0], 500)
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertTrue(migrated(self.db))
        self.assertTrue(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=2", STUDENT))
        self.assertFalse(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=9", STUDENT))
        self.assertIn("kept", self.one("SELECT body FROM legacy_json WHERE name='usercoll'")[0])
        self.assertEqual(len(Publications(self.db).feed()), 2)
        await self.update("/start")
        await self.update("/start")
        self.assertEqual(
            self.one("SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%Бот обновился%'", STUDENT)[
                0
            ],
            1,
        )
        await self.update("Дополнение")
        self.assertEqual(self.one("SELECT max(id) FROM cases")[0], 501)

    async def test_legacy_photo_draft_keeps_local_copy(self):
        migration = self.versions()
        await self.update("/new_alert", ADMIN)
        await self.update(":alert_creator change_photo", ADMIN)
        await self.update(
            {"photo": [{"file_id": "pic", "file_unique_id": "unique", "width": 10, "height": 10}]}, ADMIN
        )
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertEqual(
            self.one("SELECT content FROM files f JOIN posts p ON p.file=f.id WHERE p.status='draft'")[0],
            b"pdf fixture",
        )

    def roles_of(self, person):
        return self.receiver.directory.member(person).roles

    async def open_picker(self, actor=ADMIN):
        await self.update("/team", actor)
        await self.update(self.button("rolepick", actor), actor)
        markup = self.screen(actor)["reply_markup"]
        request = markup["keyboard"][0][0]["request_users"]
        self.assertFalse(request["user_is_bot"])
        self.assertTrue(request["request_name"])
        self.assertTrue(request["request_username"])
        return request["request_id"]

    async def share(self, person, request, actor=ADMIN):
        await self.update(
            {
                "users_shared": {
                    "request_id": request,
                    "users": [
                        {"user_id": person, "first_name": "Анна", "last_name": "Иванова", "username": "anna"}
                    ],
                }
            },
            actor,
        )

    async def choose(self, role, actor=ADMIN):
        prefix = self.button("choose:", actor).rsplit(":", 1)[0]
        await self.update(f"{prefix}:{int(role)}", actor)

    async def grant(self, person, *roles, actor=ADMIN):
        await self.share(person, await self.open_picker(actor), actor)
        for role in roles:
            await self.choose(role, actor)
        await self.update(self.button("save:", actor), actor)

    async def revoke(self, person, actor=ADMIN):
        await self.update(f":member:{person}", actor)
        await self.update(self.button("revoke:", actor), actor)
        self.assertTrue(self.roles_of(person))
        await self.update(self.button("removeaccess:", actor), actor)
        self.assertEqual(self.roles_of(person), Role.USER)

    def assert_denied(self, contact="@demo_user"):
        message = self.api.calls("answerCallbackQuery")[-1]
        self.assertTrue(message.get("show_alert"))
        self.assertIn("главному администратору", message["text"])
        self.assertIn(contact, message["text"])
        self.assertLessEqual(len(message["text"]), 200)

    async def test_roles_picker_cancel_stale_and_new_user_without_private_chat(self):
        person = 2**51 + 1
        request = await self.open_picker()
        await self.flush()
        self.assertIn("request_users", str(self.api.calls("sendMessage")))
        await self.share(person, request - 1)
        self.assertFalse(self.one("SELECT 1 FROM staff WHERE person=?", person))
        await self.update("Отмена", ADMIN)
        await self.share(person, request)
        self.assertFalse(self.one("SELECT 1 FROM staff WHERE person=?", person))
        await self.share(person, await self.open_picker())
        self.assertIn("Анна Иванова @anna", self.screen(ADMIN)["caption"])
        await self.choose(Role.MODERATOR)
        stale = self.button("save:", ADMIN)
        await self.choose(Role.ANALYST)
        await self.update(stale, ADMIN)
        self.assertEqual(self.roles_of(person), Role.USER)
        await self.update(self.button("save:", ADMIN), ADMIN)
        self.assertEqual(self.roles_of(person), Role.ANALYST | Role.MODERATOR)
        self.assertFalse(self.one("SELECT 1 FROM people WHERE id=?", person))
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=?", person))
        await self.update("/start", person)
        await self.menus.sync(self.api, now())
        self.assertIn("stats", self.scoped(person))
        self.assertNotIn("post", self.scoped(person))
        await self.update("/admin", person)
        self.assertEqual(self.button("inbox", person), ":inbox")
        self.assertNotIn("newpost", str(self.screen(person)))
        await self.revoke(person)
        await self.menus.sync(self.api, now())
        self.assertEqual(self.scoped(person), [])
        await self.update(":audit", ADMIN)
        self.assertIn("Модератор, Аналитик → Пользователь", self.screen(ADMIN)["text"])
        await self.flush()

    async def test_role_boundaries_and_stale_concurrent_changes(self):
        await self.grant(33, Role.ADMIN)
        await self.grant(44, Role.ADMIN)
        await self.grant(55, Role.EDITOR, actor=33)
        await self.update(":member:55", 33)
        await self.choose(Role.MODERATOR, 33)
        stale = self.button("save:", 33)
        await self.choose(Role.ADMIN, 33)
        self.assert_denied()
        await self.update(":link:1", 33)
        self.assert_denied()
        await self.update(":member:55", 44)
        await self.choose(Role.ANALYST, 44)
        await self.update(self.button("save:", 44), 44)
        await self.update(stale, 33)
        self.assertEqual(self.roles_of(55), Role.EDITOR | Role.ANALYST)
        await self.update(":member:44", 33)
        self.assertNotIn("choose:", str(self.screen(33)))
        await self.update(f":member:{ADMIN}", 33)
        self.assert_denied()
        await self.share(ADMIN, await self.open_picker(33), 33)
        self.assertNotIn("choose:", str(self.screen(33)))
        self.assertEqual(self.roles_of(ADMIN), Role.OWNER)
        await self.update(":member:55", ADMIN)
        await self.choose(Role.OWNER)
        self.assert_denied()
        self.assertEqual(self.one("SELECT count(*) FROM role_changes")[0], 4)

    async def test_invite_requires_owner_can_reuse_and_add_to_current_roles(self):
        await self.grant(33, Role.ADMIN)
        await self.grant(44, Role.AUTHOR)
        await self.update(":links", 33)
        self.assertNotIn("Администратор", str(self.screen(33)))
        await self.update(":link:4", 33)
        await self.update(self.button("makelink:", 33), 33)
        invitation = self.screen(33)["text"].split("?start=")[1].split()[0]
        for person in (44, 44, 55):
            await self.update("/start " + invitation, person)
        self.assertEqual(self.receiver.directory.pending(), 2)
        self.assertEqual(
            self.one("SELECT count(*) FROM queue WHERE chat=? AND payload LIKE '%approve:%'", ADMIN)[0], 2
        )
        self.assertEqual(self.roles_of(44), Role.AUTHOR)
        await self.update(":approve:1", 33)
        self.assert_denied()
        await self.update(":approve:1", 44)
        self.assert_denied()
        await self.update(":requests", ADMIN)
        await self.update(self.button("request:", ADMIN), ADMIN)
        self.assertIn("Модератор", self.screen(ADMIN)["text"])
        self.assertIn("44", self.screen(ADMIN)["text"])
        await self.update(self.button("approve:", ADMIN), ADMIN)
        await self.update(":decline:2", ADMIN)
        await self.update(":approve:2", ADMIN)
        self.assertEqual(self.roles_of(44), Role.AUTHOR | Role.MODERATOR)
        self.assertEqual(self.roles_of(55), Role.USER)
        await self.update("/start " + invitation, 55)
        await self.update(":approve:2", ADMIN)
        self.assertEqual(self.roles_of(55), Role.USER)
        self.assertEqual(self.receiver.directory.pending(), 1)
        await self.revoke(33)
        self.assertEqual(self.receiver.directory.pending(), 0)
        await self.update("/start " + invitation, 55)
        self.assertEqual(self.receiver.directory.pending(), 0)
        await self.flush()

    async def test_denial_alert_contact_and_no_effects_on_rejected_updates(self):
        await self.update(":stats")
        self.assert_denied(f"tg://user?id={ADMIN}")
        await self.update("/start", ADMIN)
        for action in (":team", ":newpost", ":approve:1", ":addtopic", ":stats", ":topics:123", ":begin:1"):
            await self.update(action)
            self.assert_denied()
        for action in (":take:1", ":talk:1", ":thread:1", ":answer:1", ":close:1", ":export:1"):
            await self.update(action, STUDENT, TEAM)
            self.assert_denied()
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat<>?", ADMIN))
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo", contact="@owner_contact")
        await self.update(":team")
        self.assert_denied("@owner_contact")
        await self.update("/team")
        self.assertIn("https://t.me/owner_contact", str(self.screen()))
        self.assertFalse(self.one("SELECT 1 FROM role_changes"))

    async def test_revoke_moderator_during_live_dialog(self):
        await self.grant(33, Role.MODERATOR)
        await self.update("Вопрос")
        await self.update(self.button("send:"))
        await self.flush()
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", 33, TEAM, source=ref)
        await self.update("/start talk_1", 33)
        await self.update(":begin:1", 33)
        await self.update(":resume:1")
        await self.update("Приватная реплика")
        self.assertTrue(self.one("SELECT 1 FROM dialogs"))
        await self.revoke(33)
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(tuple(self.one("SELECT status,assigned FROM cases")), ("open", None))
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=33 AND ticket=1 AND status='ready'"))
        self.assertTrue(self.one("SELECT 1 FROM entries WHERE payload LIKE '%Приватная%' AND draft=0"))
        await self.update(":begin:1", 33)
        self.assert_denied()
        await self.update(":talk:1", 33, TEAM, source=ref)
        self.assert_denied()
        await self.update(":talk:1", ADMIN, TEAM, source=ref)
        await self.update(":begin:1", ADMIN)
        self.assertEqual(self.one("SELECT responder FROM dialogs")[0], ADMIN)
        await self.flush()

    async def test_editor_revoked_during_input_and_before_schedule(self):
        await self.grant(33, Role.EDITOR)
        await self.update("/post", 33)
        await self.update("Пост", 33)
        await self.update(":aud:1:1", 33)
        await self.update(":when:1", 33)
        await self.update("31.12.2099 18:00", 33)
        await self.update(self.button("publish:", 33), 33)
        self.assertEqual(Publications(self.db).get(1).status, "scheduled")
        await self.update("/post", 33)
        await self.revoke(33)
        await self.update("Текст отозванного редактора", 33)
        self.assertIn("главному администратору", self.screen(33)["text"])
        self.assertEqual(Publications(self.db).get(1).status, "draft")
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        self.assertEqual(self.one("SELECT count(*) FROM posts")[0], 1)
        await self.update(":now:1", 33)
        self.assert_denied()

    async def test_author_review_lock_return_accept_and_publish(self):
        await self.grant(33, Role.AUTHOR)
        await self.grant(44, Role.EDITOR)
        await self.update("/post", 33)
        await self.update("Авторский пост", 33)
        await self.update(":aud:1:1", 33)
        await self.update(":post:1", 33)
        self.assertNotIn("Опубликовать", str(self.screen(33)))
        for action in (
            ":now:1",
            ":when:1",
            ":quick:1:1",
            ":scheduled",
            ":publish:1:0",
            ":reviews",
            ":stats",
            ":addtopic",
        ):
            await self.update(action, 33)
            self.assert_denied()
        await self.update(":view:1", 44)
        self.assert_denied()
        for decision in ("returnpost", "accept"):
            await self.update(self.button("submitpost:", 33), 33)
            await self.update(self.button("handoff:", 33), 33)
            await self.update(":aud:1:1", 33)
            self.assertEqual(len(Publications(self.db).get(1).topics), 1)
            await self.update(":reviews", 44)
            await self.update(self.button("review:", 44), 44)
            self.assertIn("Авторский пост", self.screen(44)["text"])
            await self.update(self.button(decision + ":", 44), 44)
            self.assertFalse(self.one("SELECT 1 FROM post_reviews"))
            if decision == "returnpost":
                await self.update(":post:1", 33)
        self.assertEqual(Publications(self.db).get(1).author, 44)
        self.assertEqual(Publications(self.db).get(1).status, "draft")
        await self.update(":text:1", 33)
        self.assert_denied()
        await self.update(":now:1", 44)
        await self.update(self.button("publish:", 44), 44)
        self.assertEqual(Publications(self.db).get(1).status, "sent")

    async def test_migrated_roles_and_revocations_survive_backup(self):
        migration = self.versions()
        await self.update("/reg_33", ADMIN)
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        await self.update(":team", 33)
        self.assert_denied()
        self.assertEqual(self.roles_of(33), Role.EDITOR | Role.MODERATOR)
        await self.revoke(33)
        await self.grant(44, Role.MODERATOR)
        await self.update(":link:2", ADMIN)
        await self.update(self.button("makelink:", ADMIN), ADMIN)
        invitation = self.screen(ADMIN)["text"].split("?start=")[1].split()[0]
        await self.update("/start " + invitation, 55)
        dest = self.directory / "another"
        restored = connect(restore(backup(self.directory), dest))
        self.addCleanup(restored.close)
        initialize(restored, 999, TEAM)
        receiver = VersionedReceiver(restored, TEAM, {ADMIN}, "demo", dest, ADMIN)
        self.assertIsNone(receiver.migration)
        self.assertEqual(receiver.directory.member(33).roles, Role.USER)
        self.assertEqual(receiver.directory.member(44).roles, Role.MODERATOR)
        self.assertEqual(receiver.directory.pending(), 1)
        self.assertEqual(len(receiver.directory.changes(0)), 2)

    async def test_old_review_buttons_cannot_claim_resubmitted_post(self):
        await self.grant(33, Role.AUTHOR)
        await self.update("/post", 33)
        await self.update("Версия 1", 33)
        await self.update(":aud:1:1", 33)
        await self.update(":submitpost:1", 33)
        await self.update(self.button("handoff:", 33), 33)
        withdraw = self.button("withdraw:", 33)
        await self.update(":reviews", ADMIN)
        await self.update(self.button("review:", ADMIN), ADMIN)
        stale = self.button("accept:", ADMIN)
        await self.update(withdraw, 33)
        await self.update(":text:1", 33)
        await self.update("Исправлено", 33)
        await self.update(":submitpost:1", 33)
        await self.update(self.button("handoff:", 33), 33)
        await self.update(stale, ADMIN)
        await self.update(withdraw, 33)
        self.assertEqual(Publications(self.db).get(1).author, 33)
        await self.update(":reviews", ADMIN)
        await self.update(self.button("review:", ADMIN), ADMIN)
        self.assertEqual(self.screen(ADMIN)["text"], "Исправлено")
        self.assertNotEqual(stale, self.button("accept:", ADMIN))

    async def test_admin_invite_and_notification_do_not_interrupt_owner_input(self):
        await self.update(":link:1", ADMIN)
        await self.update(self.button("makelink:", ADMIN), ADMIN)
        invitation = self.screen(ADMIN)["text"].split("?start=")[1].split()[0]
        await self.update("/post", ADMIN)
        await self.update("/start " + invitation, 33)
        await self.flush()
        notification = self.one(
            "SELECT message FROM queue WHERE chat=? AND payload LIKE '%approve:%' AND status='done'", ADMIN
        )
        self.assertEqual(self.roles_of(33), Role.USER)
        await self.update(":approve:1", ADMIN, source=notification[0])
        self.assertEqual(self.roles_of(33), Role.ADMIN)
        await self.update("Мой новый пост", ADMIN)
        self.assertEqual(Publications(self.db).get(1).payload["text"], "Мой новый пост")
        await self.update("/start", 33)
        await self.menus.sync(self.api, now())
        self.assertIn("team", self.scoped(33))
        await self.update(":link:32", ADMIN)
        self.assert_denied()
        await self.update(":member:33", ADMIN)
        await self.choose(Role.ANALYST)
        await self.update(self.button("save:", ADMIN), ADMIN)
        self.assertEqual(self.roles_of(33), Role.ADMIN | Role.ANALYST)

    async def test_external_callbacks_and_group_replies_require_current_rights(self):
        await self.update("/start", ADMIN)
        await self.update("Сообщение для команды")
        await self.update(self.button("send:"))
        await self.flush()
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", 33, -987, source=ref)
        self.assert_denied()
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=-987"))
        await self.update("Забытый ответ", 33, TEAM, ref=ref)
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE side='team'"))
        await self.grant(33, Role.MODERATOR)
        await self.update("Ответ", 33, TEAM, ref=ref)
        entry = self.one("SELECT id FROM entries WHERE side='team'")[0]
        await self.revoke(33)
        await self.update(f":answer:{entry}", 33, TEAM)
        self.assert_denied()
        self.assertFalse(self.one("SELECT 1 FROM entries WHERE side='team'"))
        await self.update(":inbox", 33, TEAM)
        self.assert_denied()

    async def test_configured_admin_revocation_and_role_pagination(self):
        self.receiver = Receiver(self.db, TEAM, {ADMIN, 33}, "demo", owner=ADMIN)
        await self.revoke(33)
        self.receiver = Receiver(self.db, TEAM, {ADMIN, 33}, "demo", owner=ADMIN)
        self.assertEqual(self.roles_of(33), Role.USER)
        self.receiver.directory.import_roles(set(range(101, 111)), Role.ANALYST)
        await self.update("/team", ADMIN)
        await self.update(self.button("team:1", ADMIN), ADMIN)
        self.assertTrue(self.button("team:0", ADMIN))
        await self.update("/admin", 101)
        self.assertNotIn("newpost", str(self.screen(101)))
        self.assertNotIn("team", str(self.screen(101)))
        await self.update(":stats", 101)
        self.assertIn("Статистика СНО", self.screen(101)["text"])
        await self.update(self.button("reportsections:", 101), 101)
        self.assertIn("Подписки", str(self.screen(101)))
        await self.update(":newpost", 101)
        self.assert_denied()

    async def test_old_group_member_cannot_resume_after_upgrade(self):
        await self.grant(33, Role.MODERATOR)
        await self.update("До перехода на роли")
        await self.update(self.button("send:"))
        await self.flush()
        ref = Outbox(self.db).card(TEAM, 1)
        await self.update(":talk:1", 33, TEAM, source=ref)
        await self.update(":begin:1", 33)
        await self.update(":resume:1")
        self.assertTrue(self.one("SELECT 1 FROM dialogs"))
        # Simulate the last version with a live chat and no staff directory.
        self.db.execute("DROP TABLE staff")
        initialize(self.db, 999, TEAM)
        self.receiver = Receiver(self.db, TEAM, {ADMIN}, "demo")
        self.assertFalse(self.one("SELECT 1 FROM dialogs"))
        self.assertEqual(self.one("SELECT status FROM cases")[0], "open")
        self.assertFalse(self.one("SELECT 1 FROM people WHERE state LIKE 'live:%'"))
        await self.update("Новый вопрос")
        self.assertFalse(self.one("SELECT 1 FROM queue WHERE chat=33 AND payload LIKE '%Новый вопрос%'"))

    def invite_role(self, role, actor=ADMIN):
        prefix = self.button("pickrole:", actor).rsplit(":", 1)[0]
        return f"{prefix}:{int(role)}"

    async def test_multirole_invite_shows_one_guide_and_grants_one_request(self):
        await self.grant(33, Role.AUTHOR)
        await self.update(":links", ADMIN)
        self.assertNotIn("makelink:", str(self.screen(ADMIN)))
        await self.flush()
        self.assertEqual(len(self.api.calls("sendPhoto")), 1)
        upload = self.api.calls("sendPhoto")[0]["photo"]
        data = b"".join([chunk async for chunk in upload.read(self.api)])
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        message = Outbox(self.db).visible_screen(ADMIN)[0]
        for role in (Role.EDITOR, Role.MODERATOR):
            await self.update(self.invite_role(role), ADMIN, source=message)
            await self.flush()
        self.assertEqual(len(self.api.calls("sendPhoto")), 1)
        self.assertEqual([r["message_id"] for r in self.api.calls("editMessageCaption")], [message, message])
        self.assertEqual(str(self.screen(ADMIN)).count("✅"), 2)
        self.assertFalse(self.one("SELECT 1 FROM role_links"))
        await self.update(self.button("makelink:", ADMIN), ADMIN)
        await self.flush()
        summary = "Редактор, Модератор"
        self.assertIn(summary, self.screen(ADMIN)["text"])
        invitation = self.screen(ADMIN)["text"].split("?start=")[1].split()[0]
        await self.update(self.button("links:", ADMIN), ADMIN)
        self.assertEqual(str(self.screen(ADMIN)).count("✅"), 2)
        await self.update("/start " + invitation, 33)
        self.assertIn(summary, self.screen(33)["text"])
        self.assertEqual(self.roles_of(33), Role.AUTHOR)
        self.assertEqual(self.receiver.directory.pending(), 1)
        await self.update(":requests", ADMIN)
        self.assertIn(summary, str(self.screen(ADMIN)))
        await self.update(self.button("request:", ADMIN), ADMIN)
        self.assertIn(summary, self.screen(ADMIN)["text"])
        await self.update(self.button("approve:", ADMIN), ADMIN)
        self.assertEqual(self.roles_of(33), Role.EDITOR | Role.MODERATOR | Role.AUTHOR)
        self.assertEqual(self.receiver.directory.pending(), 0)
        await self.update("/start " + invitation, 33)
        self.assertIn("уже есть", self.screen(33)["text"])
        self.assertEqual(self.receiver.directory.pending(), 0)

    async def test_invite_can_clear_roles_and_rejects_stale_confirmations(self):
        await self.update(":links", ADMIN)
        await self.update(self.invite_role(Role.AUTHOR), ADMIN)
        stale = self.button("makelink:", ADMIN)
        await self.update(self.invite_role(Role.AUTHOR), ADMIN)
        self.assertNotIn("makelink:", str(self.screen(ADMIN)))
        await self.update(stale, ADMIN)
        await self.update(self.invite_role(Role.ANALYST), ADMIN)
        await self.update(stale, ADMIN)
        await self.update(":links", ADMIN)
        await self.update(self.invite_role(Role.AUTHOR), ADMIN)
        await self.update(stale, ADMIN)
        self.assertFalse(self.one("SELECT 1 FROM role_links"))
        await self.update(self.button("makelink:", ADMIN), ADMIN)
        self.assertEqual(self.one("SELECT role FROM role_links")[0], Role.AUTHOR)

    async def test_invite_multiple_roles_never_bypasses_owner_rights(self):
        await self.grant(33, Role.ADMIN)
        for mask, actor in ((3, 33), (33, ADMIN), (64, 33), (128, ADMIN)):
            await self.update(f":links:{mask}", actor)
            self.assert_denied()
        await self.update(":links", 33)
        await self.update(self.invite_role(Role.MODERATOR, 33), 33)
        await self.update(self.invite_role(Role.ADMIN, 33), 33)
        self.assert_denied()
        await self.update(self.invite_role(Role.EDITOR, 33), 33)
        await self.update(self.button("makelink:", 33), 33)
        self.assertEqual(self.one("SELECT role FROM role_links")[0], Role.MODERATOR | Role.EDITOR)
        invitation = self.screen(33)["text"].split("?start=")[1].split()[0]
        await self.update("/start " + invitation, 44)
        await self.update(":decline:1", ADMIN)
        self.assertEqual(self.roles_of(44), Role.USER)
        self.assertIn(
            "Редактор, Модератор", self.one("SELECT payload FROM queue WHERE chat=44 ORDER BY id DESC")[0]
        )

    async def modern(self):
        migration = self.versions()
        await self.register_legacy()
        await self.update("/reg_33", ADMIN)
        await self.update("/set_history Афиша", ADMIN)
        await self.update("/migrate", ADMIN)
        await migration.transfer()

    async def confirm_rollback(self):
        await self.update("/rollback", ADMIN)
        await self.update(self.button("revert:", ADMIN), ADMIN)
        self.assertEqual(setting(self.db, "rollback_requested"), "1")
        self.assertTrue(migrated(self.db))

    async def test_round_trip_retains_posts_timers_and_profiles(self):
        await self.modern()
        original = (self.directory / "db_test/usercoll.json").read_bytes()
        await self.update("/name")
        await self.update("Новая подпись")
        await self.update(":toggle:17")
        posts = Publications(self.db)
        scheduled_post = posts.create(ADMIN, {"text": "По подписке"}, None)
        posts.toggle_topic(scheduled_post, 9)
        posts.schedule(scheduled_post, now() + 3600)
        draft = posts.create(ADMIN, {"text": "Черновик"}, None)
        await self.receiver.maintain()
        folder = self.directory / "db_rollback"
        data = json.loads((folder / "usercoll.json").read_text())
        self.assertEqual(data[str(STUDENT)]["name"], "Новая подпись")
        self.assertEqual(json.loads((folder / "salerts.json").read_text()), {})
        await self.update(":toggle:7")
        await self.confirm_rollback()
        await self.receiver.maintain()
        self.assertFalse(migrated(self.db))
        self.assertFalse(self.receiver.migration.source.users[STUDENT]["maths"])
        await self.update("Это не вопрос")
        self.assertFalse(self.one("SELECT 1 FROM cases"))
        await self.update("/start")
        await self.update("/team")
        await self.update("/toggle_it")
        self.assertEqual(posts.subscribers(scheduled_post), [])
        await self.update("/toggle_it")
        self.assertEqual(posts.subscribers(scheduled_post), [STUDENT])
        await self.update("Новый вопрос")
        self.assertEqual(self.one("SELECT alias FROM cases")[0], "Новая подпись")
        await self.update("/start", ADMIN)
        await self.update("/del_33", ADMIN)
        await self.update("/reg_44", ADMIN)
        for step in (
            "/new_alert",
            ":alert_creator change_text",
            "Новый <анонс>",
            ":alert_creator toggle?tag=it",
            ":alert_creator alert_final",
        ):
            await self.update(step, ADMIN)
        self.assertEqual(len(posts.feed()), 2)
        (folder / "usercoll.json").write_text("bad")
        migration = self.versions()
        self.assertEqual(migration.source.folder, folder)
        self.assertEqual(migration.source.users[STUDENT]["name"], "Новая подпись")
        self.assertEqual(self.roles_of(33), Role.USER)
        self.assertEqual(self.roles_of(44), Role.MODERATOR | Role.EDITOR)
        posts.schedule(scheduled_post, now() - 1)
        task = asyncio.create_task(scheduler(self.db, asyncio.Event()))
        try:
            async with asyncio.timeout(2):
                while posts.get(scheduled_post).status != "sent":
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertIsNone(self.versions())
        self.assertEqual(self.roles_of(33), Role.USER)
        self.assertEqual(posts.get(draft).status, "draft")
        self.assertEqual(len(posts.feed()), 3)
        self.assertEqual(
            [x[0] for x in self.db.execute("SELECT chat FROM queue WHERE post=?", (scheduled_post,))],
            [STUDENT],
        )
        self.assertTrue(self.one("SELECT 1 FROM subscriptions WHERE person=? AND topic=17", STUDENT))
        self.assertEqual((self.directory / "db_test/usercoll.json").read_bytes(), original)
        self.assertFalse(self.one("PRAGMA foreign_key_check"))

    async def test_owner_only_rollback_expires_and_cannot_replay(self):
        await self.modern()
        await self.menus.sync(self.api, now())
        self.assertIn("rollback", self.scoped(ADMIN))
        self.assertNotIn("rollback", self.scoped(33))
        await self.update("/admin", ADMIN)
        await self.update(self.button("rollback", ADMIN), ADMIN)
        stale = self.button("revert:", ADMIN)
        await self.update(stale, 33)
        self.assert_denied()
        await self.update(":admin", ADMIN)
        await self.update(stale, ADMIN)
        self.assertEqual(setting(self.db, "rollback_requested"), "0")
        await self.update("/rollback", ADMIN)
        confirm = self.button("revert:", ADMIN)
        started = now() - bridge.WINDOW
        self.db.execute("UPDATE meta SET value=? WHERE key='migration_time'", (str(started),))
        self.assertTrue(bridge.available(self.db, started + bridge.WINDOW - 1))
        self.assertFalse(bridge.available(self.db, started + bridge.WINDOW))
        self.versions()
        await self.update(confirm, ADMIN)
        await self.receiver.maintain()
        await self.menus.sync(self.api, now())
        self.assertNotIn("rollback", self.scoped(ADMIN))
        self.assertEqual(setting(self.db, "rollback_closed"), "1")
        self.assertEqual(setting(self.db, "rollback_requested"), "0")
        self.assertFalse((self.directory / "db_rollback").exists())
        self.assertTrue(migrated(self.db))

    async def test_rollback_verification_failure_keeps_modern_receiver(self):
        await self.modern()
        for target in ("sno.legacy.runtime.backup", "sno.legacy.bridge.synchronize"):
            await self.confirm_rollback()
            with patch(target, side_effect=OSError):
                await self.receiver.maintain()
            self.assertTrue(migrated(self.db))
            self.assertTrue(self.receiver.open.is_set())
            self.assertEqual(setting(self.db, "rollback_requested"), "0")
            await self.update("/start")
            self.assertIn("СНО НИЯУ МИФИ", self.screen()["text"])

    async def test_aiogram_throttle_and_persistent_flood_wait(self):
        traffic = Traffic(self.db)
        traffic.start = 0
        calls = []

        async def request(bot, method, timeout=None):
            calls.append((method, asyncio.get_running_loop().time()))
            if method.__api_method__ == "editMessageText":
                raise TelegramRetryAfter(method, "retry", 10)
            return True

        async with Bot("999:offline") as bot:
            bot.session.middleware(traffic)
            with patch.object(bot.session, "make_request", request):
                await bot.send_message(TEAM, "Текст")
                self.assertFalse(traffic.ready(TEAM))
                self.assertEqual(traffic.chats[TEAM].time_period, 3.1)
                await bot.send_message(STUDENT, "Текст")
                self.assertGreaterEqual(calls[-1][1] - calls[0][1], 0.045)
                self.assertFalse(traffic.ready(STUDENT))
                with self.assertRaises(TelegramRetryAfter):
                    await bot.edit_message_text("Новый текст", chat_id=STUDENT, message_id=1)
                self.assertGreaterEqual(calls[-1][1] - calls[-2][1], 1)
                resumed = Traffic(self.db)
                resumed.start = 0
                self.assertFalse(resumed.ready(77))
                self.assertGreaterEqual(resumed.until, now() + 9)
                await bot.answer_callback_query("id", text="а" * 220)
                self.assertEqual(len(calls[-1][0].text), 200)
                with self.assertRaises(TelegramRetryAfter):
                    await bot.copy_message(88, STUDENT, 1)
                with self.assertRaises(TelegramLimitError):
                    await bot.send_message(33, "а" * 4097)
                self.assertEqual(len(calls), 4)

    async def test_bot_api_boundaries_and_oversized_input(self):
        keyboard([("OK", "😀" * 16)])
        for bad in ("", "я" * 33, "😀" * 17):
            with self.assertRaises(TelegramLimitError):
                keyboard([("X", bad)])
        validate({"text": "<b>" + "я" * 4096 + "</b>", "parse_mode": "HTML"})
        validate({"caption": "😀" * 1024, "caption_entities": [{"offset": 2, "length": 2046}]})
        for payload in (
            {"caption": "я" * 1025},
            {"text": "я" * 4097},
            {"text": "😀", "entities": [{"offset": 1, "length": 1}]},
            {"vcard": "я" * 1025},
            {"question": "?", "options": [{"text": "а"}] * 13},
            {"commands": [{"command": "X", "description": "д"}]},
        ):
            with self.assertRaises(TelegramLimitError):
                validate(payload)
        await self.update("/post", ADMIN)
        await self.update(dict(DOC, caption="я" * 1025), ADMIN)
        self.assertIn("1024", self.screen(ADMIN)["text"])
        self.assertFalse(self.one("SELECT 1 FROM files"))
        self.assertFalse(self.one("SELECT 1 FROM posts"))
        await self.update(dict(DOC, caption="я" * 1024), ADMIN)
        self.assertTrue(self.one("SELECT 1 FROM posts"))

    async def test_real_sender_paces_broadcast_and_preserves_chat_order(self):
        traffic = Traffic(self.db)
        traffic.start = 0
        outbox = Outbox(self.db)
        outbox.enqueue(TEAM, "sendMessage", {"text": "Вопрос 1"})
        outbox.enqueue(TEAM, "sendMessage", {"text": "Вопрос 2"})
        people = range(100, 135)
        self.db.executemany("INSERT INTO people(id,created) VALUES (?,0)", ((person,) for person in people))
        self.db.executemany("INSERT INTO subscriptions VALUES (?,1)", ((person,) for person in people))
        posts = Publications(self.db)
        num = posts.create(ADMIN, {"text": "Рассылка"}, None)
        posts.toggle_topic(num, 1)
        posts.schedule(num, now())
        with transaction(self.db):
            publish_due(posts, outbox, now(), immediate_id=num)
        self.db.execute("DELETE FROM subscriptions WHERE person=105")
        stop = asyncio.Event()
        calls = []

        async def offline(bot, method, timeout=None):
            calls.append((method.chat_id, method.text, asyncio.get_running_loop().time()))
            if len(calls) == 36:
                stop.set()
            return await self.api(method)

        async with Bot("999:offline") as bot:
            bot.session.middleware(traffic)
            with patch.object(bot.session, "make_request", offline):
                await asyncio.wait_for(sender(self.db, bot, TEAM, traffic, stop), 10)
        group = [call for call in calls if call[0] == TEAM]
        self.assertEqual([x[1] for x in group], ["Вопрос 1", "Вопрос 2"])
        self.assertGreaterEqual(group[-1][2] - group[0][2], 3.05)
        self.assertTrue(all(b[2] - a[2] > 0.044 for a, b in itertools.pairwise(calls)))
        self.assertNotEqual(calls[1][0], TEAM)
        self.assertNotIn(105, [c[0] for c in calls])
        self.assertEqual(outbox.totals(num), {"done": 34, "skipped": 1})

    async def test_automatic_role_upgrade_only_for_untouched_grants(self):
        self.db.execute("INSERT INTO meta VALUES('legacy_editors','[33,44,55]')")
        self.db.executemany(
            "INSERT INTO staff(person,roles,version) VALUES (?,?,?)", [(33, 2, 1), (44, 0, 2), (55, 2, 1)]
        )
        self.db.execute("INSERT INTO role_changes(actor,person,previous,current,created) VALUES(22,55,0,2,0)")
        self.versions()
        self.assertEqual(self.roles_of(33), Role.EDITOR | Role.MODERATOR)
        self.assertEqual(self.roles_of(44), Role.USER)
        self.assertEqual(self.roles_of(55), Role.EDITOR)

    async def test_rollback_waits_for_inflight_action_then_projects_last_change(self):
        await self.modern()
        await self.confirm_rollback()
        started = asyncio.Event()
        finish = asyncio.Event()
        route = self.receiver.route

        async def paused(bot, update):
            started.set()
            await finish.wait()
            await route(bot, update)

        with patch.object(self.receiver, "route", paused):
            task = asyncio.create_task(self.update(":toggle:9"))
            await started.wait()
            change = asyncio.create_task(self.receiver.maintain())
            try:
                async with asyncio.timeout(3):
                    while self.receiver.open.is_set():
                        await asyncio.sleep(0.01)
                self.assertTrue(migrated(self.db))
            finally:
                finish.set()
                await asyncio.gather(task, change)
        self.assertFalse(migrated(self.db))
        self.assertFalse(self.receiver.migration.source.users[STUDENT]["it"])
        self.assertTrue(self.receiver.open.is_set())

    async def test_overlapping_registration_keeps_name_and_historical_topic(self):
        folder = self.directory / "db_test"
        folder.mkdir()
        row = {"id": STUDENT, "magistracy": True}
        original = {"named": {**row, "name": "Иван"}, "partial": row}
        (folder / "usercoll.json").write_text(json.dumps(original))
        migration = self.versions()
        self.assertEqual(migration.source.users[STUDENT]["name"], "Иван")
        await self.update("/migrate", ADMIN)
        await migration.transfer()
        self.assertIsNone(self.versions())
        self.assertEqual(self.one("SELECT alias FROM people WHERE id=?", STUDENT)[0], "Иван")
        self.assertTrue(
            self.one(
                "SELECT 1 FROM subscriptions JOIN topics ON topic=id WHERE person=? AND title='Магистратура'",
                STUDENT,
            )
        )

    async def test_conflicting_registrations_fail_closed(self):
        folder = self.directory / "db_test"
        folder.mkdir()
        path = folder / "usercoll.json"
        for conflicting in ({"access_level": 1}, {"name": "Борис"}, {"it": False}):
            row = {"id": STUDENT, "name": "Иван", "it": True}
            path.write_text(json.dumps({"a": row, "b": {**row, **conflicting}}))
            with self.assertRaises(ValueError):
                self.versions()

    async def test_channel_keeps_private_owner_commands_and_old_reply_links(self):
        self.versions()
        await self.register_legacy()
        menus = CommandMenus(CommandScopes(self.db), TEAM, {ADMIN}, ADMIN, channel=True)
        self.assertNotIn(TEAM, dict(menus.changes(now())))
        self.assertIn("migrate", dict(menus.changes(now()))[ADMIN])
        await self.update("/start 11_721", ADMIN)
        await self.update("Ответ по старой карточке", ADMIN)
        self.assertFalse(
            self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%старой карточке%'", STUDENT)
        )
        await self.update(":send_anonymously", ADMIN)
        self.assertTrue(
            self.one("SELECT 1 FROM queue WHERE chat=? AND payload LIKE '%старой карточке%'", STUDENT)
        )
        self.assertFalse(self.one("SELECT 1 FROM cases"))

    async def test_standby_cannot_start_polling_before_lock_release(self):
        from main import claim_polling

        path = self.directory / "bot.lock"
        with path.open("a") as active, path.open("a") as replacement:
            await claim_polling(active, None)
            task = asyncio.create_task(claim_polling(replacement, self.directory))
            await asyncio.sleep(0)
            self.assertTrue((self.directory / "standby").is_file())
            self.assertFalse(task.done())
            active.close()
            await asyncio.wait_for(task, 2)
            with path.open("a") as duplicate, self.assertRaises(BlockingIOError):
                await claim_polling(duplicate, None)
