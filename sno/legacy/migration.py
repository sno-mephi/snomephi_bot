"""Build and validate an import away from polling. Publish it in one SQLite commit."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass, field

from sno.domain import Link
from sno.legacy.catalog import TOPIC_NAMES, buttons, draft, payload, timestamp
from sno.legacy.store import Collections, decode, migrated
from sno.sqlite.audit import record
from sno.sqlite.database import backup, encode, set_value, setting, transaction
from sno.sqlite.outbox import Outbox
from sno.sqlite.roles import LEGACY_STAFF, Directory
from sno.telegram.context import queue

logger = logging.getLogger(__name__)
ALL = "Рассылки по таймеру"


@dataclass
class Publication:
    author: int
    body: str
    links: str
    status: str
    topics: set[str]
    due: int | None = None
    photo_uid: str | None = None


@dataclass
class Plan:
    users: list[tuple[int, str | None]] = field(default_factory=list)
    subscriptions: list[tuple[int, str]] = field(default_factory=list)
    disabled: list[tuple[int, str]] = field(default_factory=list)
    editors: set[int] = field(default_factory=set)
    posts: list[Publication] = field(default_factory=list)
    counter: int = 0


def publication(row: dict, author: int, status: str, topics: set[str]) -> Publication:
    links = []
    for label, url in buttons(row):
        if status == "draft" and not (label and url):
            continue
        link = Link(label, url)
        links.append([[link.label, link.url]])
    due = timestamp(row["time"]) if status == "scheduled" else None
    return Publication(author, encode(payload(row)), encode(links), status, topics, due, row.get("photo_uid"))


def prepare(snapshot: dict[str, str], owner: int) -> Plan:
    plan = Plan()
    timers = decode(snapshot["salerts"])
    for row in decode(snapshot["usercoll"]).values():
        uid = int(row["id"])
        if uid == -1:
            plan.counter = max(0, int(row["content"]))
            continue
        if uid == -2:
            if row.get("text") and not row.get("_modern_post"):
                plan.posts.append(publication(row, owner, "sent", {"Афиша недели"}))
            continue
        if uid <= 0:
            raise ValueError("Unknown legacy service record")
        alias = None if row.get("_anonymous") else row.get("name")
        if alias is not None and not isinstance(alias, str):
            raise ValueError("Invalid name")
        plan.users.append((uid, alias))
        if int(row.get("access_level", 0)) >= 1:
            plan.editors.add(uid)
        if uid in plan.editors or row.get("_editor"):
            post = draft(row.get("_paused_alert") or row)
            if post and (post.get("text") or post.get("photo")):
                topics = {TOPIC_NAMES[tag] for tag in post.get("tags", [])}
                plan.posts.append(publication(post, uid, "draft", topics))
        for tag, title in TOPIC_NAMES.items():
            value = row.get(tag, False)
            if value not in (True, False):
                raise ValueError("Invalid subscription")
            if value:
                plan.subscriptions.append((uid, title))
            elif tag in row:
                plan.disabled.append((uid, title))
        if timers:
            plan.subscriptions.append((uid, ALL))

    # postcoll keeps one most recent post per tag. A multi-tag post should appear once.
    seen = {}
    for row in decode(snapshot["postcoll"]).values():
        if row.get("_modern_post"):
            continue
        post = publication(row, owner, "sent", {TOPIC_NAMES[row["tag"]]})
        key = (post.body, post.links)
        if key in seen:
            seen[key].topics.update(post.topics)
        else:
            seen[key] = post
            plan.posts.append(post)
    for row in timers.values():
        plan.posts.append(publication(row, owner, "scheduled", {ALL}))
    return plan


def save_publication(db: sqlite3.Connection, post: Publication, topics: dict[str, int], now: int):
    result = db.execute(
        """INSERT INTO posts(author,payload,buttons,status,due,published,file)
           VALUES (?,?,?,?,?,?,(SELECT id FROM files WHERE uid=?))""",
        (
            post.author,
            post.body,
            post.links,
            post.status,
            post.due,
            now if post.status == "sent" else None,
            post.photo_uid,
        ),
    )
    db.executemany(
        "INSERT INTO post_topics VALUES (?,?)", ((result.lastrowid, topics[t]) for t in post.topics)
    )
    return result.lastrowid


def apply(db: sqlite3.Connection, plan: Plan, owner: int):
    now = int(time.time())
    with transaction(db):
        if setting(db, "migration") != "running":
            raise ValueError("No migration request")
        db.executemany(
            """INSERT INTO people(id,alias,created) VALUES (?,?,?)
               ON CONFLICT(id) DO UPDATE SET alias=coalesce(excluded.alias,people.alias)""",
            ((uid, name, now) for uid, name in plan.users),
        )
        titles = set(TOPIC_NAMES.values()) | {title for _, title in plan.subscriptions}
        titles.update(title for post in plan.posts for title in post.topics)
        db.executemany("INSERT OR IGNORE INTO topics(title) VALUES (?)", ((t,) for t in sorted(titles)))
        topics = dict(db.execute("SELECT title,id FROM topics"))
        db.executemany(
            "INSERT OR IGNORE INTO subscriptions VALUES (?,?)",
            ((uid, topics[t]) for uid, t in plan.subscriptions),
        )
        db.executemany(
            "DELETE FROM subscriptions WHERE person=? AND topic=?",
            ((uid, topics[t]) for uid, t in plan.disabled),
        )
        for post in plan.posts:
            save_publication(db, post, topics, now)
        current = db.execute("SELECT seq FROM sqlite_sequence WHERE name='cases'").fetchone()
        if current:
            db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='cases'", (plan.counter,))
        else:
            db.execute("INSERT INTO sqlite_sequence VALUES ('cases',?)", (plan.counter,))
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Migration integrity check failed")
        db.execute("""CREATE TABLE IF NOT EXISTS old_keyboards(
            person INTEGER PRIMARY KEY REFERENCES people ON DELETE CASCADE)""")
        db.executemany(
            "INSERT OR IGNORE INTO old_keyboards VALUES (?)",
            ((uid,) for uid, name in plan.users if uid != owner),
        )
        Directory(db, owner).import_roles(plan.editors, LEGACY_STAFF)
        set_value(db, "legacy_editors", encode(sorted(plan.editors)))
        set_value(db, "migration", "done")
        set_value(db, "migration_time", int(time.time()))
        record(db, now, owner, "migration")
        for key in ("rollback_requested", "rollback_closed", "mirror_time", "bridge_return"):
            set_value(db, key, 0)
        set_value(db, "backup", 0)
        queue(
            Outbox(db),
            owner,
            {
                "text": f"✅ Миграция завершена. Пользователей из JSON — {len(plan.users)}, записей публикаций — {len(plan.posts)}. Новая версия доступна через /start.",
                "reply_markup": {"remove_keyboard": True},
            },
        )


class Migration:
    def __init__(self, source: Collections, owner: int):
        self.source = source
        self.db = source.db
        self.owner = owner
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        if setting(self.db, "migration") == "running":
            self.wake.set()

    def request(self):
        if migrated(self.db):
            return "Миграция уже завершена. Новая версия запущена."
        if setting(self.db, "migration") == "running":
            return "Перенос уже идёт. Сообщу о завершении."
        set_value(self.db, "migration", "running")
        record(self.db, int(time.time()), self.owner, "migration", outcome="requested")
        self.wake.set()
        return "Начал перенос в фоне. Пока работает старая версия."

    async def transfer(self):
        backed_up = False
        while setting(self.db, "migration") == "running":
            self.source.flush()
            version = self.source.revision
            plan = await asyncio.to_thread(prepare, self.source.saved.copy(), self.owner)
            if self.source.revision != version:
                continue
            if not backed_up:
                await asyncio.to_thread(backup, self.source.folder.parent)
                backed_up = True
            async with self.lock:
                if self.source.revision != version:
                    continue
                apply(self.db, plan, self.owner)
                logger.info("Migration completed: %d users", len(plan.users))

    async def run(self, stop: asyncio.Event):
        while not stop.is_set() and not migrated(self.db):
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=1)
            except TimeoutError:
                continue
            self.wake.clear()
            try:
                await self.transfer()
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
                OverflowError,
                OSError,
                sqlite3.Error,
            ) as exc:
                logger.error("Migration failed: %s", type(exc).__name__)
                with transaction(self.db):
                    set_value(self.db, "migration", "failed")
                    record(self.db, int(time.time()), self.owner, "migration", outcome="failed")
                    queue(
                        Outbox(self.db),
                        self.owner,
                        "Перенос не завершён. Бот остался в старом режиме. Проверьте JSON и повторите /migrate.",
                    )
