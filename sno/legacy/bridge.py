"""A verified projection of compatible SQLite data for the embedded legacy interface."""

import json
import time
from contextlib import closing
from html import escape
from pathlib import Path
from sqlite3 import Connection

from sno.application.access import Access, Role
from sno.legacy.catalog import TOPIC_NAMES
from sno.legacy.store import FILES, FOLDER, decode, migrated, replace
from sno.sqlite.database import connect, encode, setting

WINDOW = 14 * 86400
INTERVAL = 30


def deadline(db: Connection) -> int:
    started = int(setting(db, "migration_time", "0"))
    if not started or not migrated(db) or setting(db, "rollback_closed") == "1":
        return 0
    return started + WINDOW


def available(db: Connection, now: int) -> bool:
    return now < deadline(db)


def project(db: Connection, owner: int) -> dict[str, str]:
    tags = {title: tag for tag, title in TOPIC_NAMES.items()}
    active: dict[int, set[str]] = {}
    for uid, title in db.execute("SELECT person,title FROM subscriptions JOIN topics ON topic=topics.id"):
        if title in tags:
            active.setdefault(uid, set()).add(tags[title])
    users = {}
    seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='cases'").fetchone()
    users["counter"] = {"id": -1, "content": seq[0] if seq else 0}
    for uid, alias, roles in db.execute(
        """SELECT id,alias,coalesce(roles,0) FROM people LEFT JOIN staff ON person=id
           UNION ALL SELECT person,NULL,roles FROM staff WHERE roles<>0
           AND NOT EXISTS (SELECT 1 FROM people WHERE id=staff.person)"""
    ):
        access = Access(Role(roles))
        row = {"id": uid, "name": alias or "Без имени", "_resume": True}
        if not alias:
            row["_anonymous"] = True
        row["_editor"] = access.allows(Role.EDITOR)
        if uid == owner:
            row["access_level"] = 3
        elif access.allows(Role.EDITOR) and access.allows(Role.MODERATOR):
            row["access_level"] = 1
        for tag in TOPIC_NAMES:
            row[tag] = tag in active.get(uid, ())
        users[str(uid)] = row
    posts = {}
    for title, number, body, links in db.execute(
        """SELECT t.title,p.id,p.payload,p.buttons FROM topics t JOIN posts p ON p.id=(
            SELECT p2.id FROM post_topics pt JOIN posts p2 ON p2.id=pt.post
            WHERE pt.topic=t.id AND p2.status='sent'
            ORDER BY p2.published DESC,p2.id DESC LIMIT 1)"""
    ):
        payload = json.loads(body)
        text = payload.get("text") or payload.get("caption") or ""
        if payload.get("parse_mode") != "HTML":
            text = escape(text)
        if title == "Афиша недели" and text:
            users["week"] = {"id": -2, "text": text, "_modern_post": number}
        if title in tags and (text or payload.get("photo")):
            tag = tags[title]
            posts[tag] = {
                "tag": tag,
                "text": text,
                "photo": payload.get("photo"),
                "_modern_post": number,
                "keyboard": [{"name": r[0][0], "url": r[0][1]} for r in json.loads(links)],
            }
    # Legacy salerts broadcast to everybody. SQLite keeps ownership of targeted timers.
    return {"usercoll": encode(users), "postcoll": encode(posts), "salerts": "{}"}


def synchronize(directory: Path, owner: int) -> dict[str, str]:
    with closing(connect(directory / "sno.sqlite")) as db:
        db.execute("BEGIN")
        until = deadline(db)
        if int(time.time()) >= until:
            raise TimeoutError("Rollback window closed")
        snapshot = project(db, owner)
    folder = directory / FOLDER
    folder.mkdir(exist_ok=True, mode=0o700)
    for name in FILES:
        if int(time.time()) >= until:
            raise TimeoutError("Rollback window closed")
        path = folder / (name + ".json")
        if not path.exists() or path.read_text(encoding="utf-8") != snapshot[name]:
            replace(path, snapshot[name])
        data = path.read_text(encoding="utf-8")
        if data != snapshot[name]:
            raise ValueError("JSON verification failed")
        decode(data)
    return snapshot
