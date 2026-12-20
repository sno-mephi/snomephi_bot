"""The three original collections, with atomic file replacement and crash recovery."""

import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection

from sno.sqlite.database import encode, setting, transaction

FILES = ("usercoll", "postcoll", "salerts")


def decode(source: str) -> dict:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return obj

    records = json.loads(source, object_pairs_hook=unique)
    if not isinstance(records, dict) or not all(isinstance(row, dict) for row in records.values()):
        raise ValueError("Invalid collection")
    return records


def insert(records: dict, row: dict):
    records[secrets.token_hex(15).upper()] = row


def replace(path: Path, data: str):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    folder = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


class Collections:
    def __init__(self, db: Connection, directory: Path, owner: int):
        self.db = db
        self.folder = directory / "db_test"
        self.folder.mkdir(exist_ok=True, mode=0o700)
        self.files = {name: self.folder / (name + ".json") for name in FILES}
        self.saved: dict[str, str] = {}
        self.revision = 0
        with transaction(db):
            db.execute("""CREATE TABLE IF NOT EXISTS legacy_json(
                name TEXT PRIMARY KEY, body TEXT NOT NULL, pending INTEGER NOT NULL)""")
            self.load()
            self.ensure(-1, content=db.execute("SELECT coalesce(max(id),0) FROM cases").fetchone()[0])
            self.ensure(owner)["access_level"] = 3
            self.save()
        self.flush()

    def load(self):
        journal = {row["name"]: row for row in self.db.execute("SELECT * FROM legacy_json")}
        for name, path in self.files.items():
            previous = journal.get(name)
            if previous and (previous["pending"] or not path.exists()):
                data = previous["body"]
                self.db.execute("UPDATE legacy_json SET pending=1 WHERE name=?", (name,))
            else:
                data = path.read_text(encoding="utf-8") if path.exists() else "{}"
            self.saved[name] = previous["body"] if previous else ""
            setattr(self, name, decode(data))
        self.index()

    usercoll: dict
    postcoll: dict
    salerts: dict

    def index(self):
        self.users = {}
        for record in self.usercoll.values():
            uid = int(record["id"])
            if uid in self.users:
                raise ValueError("Duplicate legacy user")
            self.users[uid] = record

    def reload_users(self, owner: int):
        self.usercoll = decode(self.files["usercoll"].read_text(encoding="utf-8"))
        self.index()
        if -1 not in self.users:
            raise ValueError("Missing question counter")
        self.ensure(owner)["access_level"] = 3

    def ensure(self, uid: int, **defaults) -> dict:
        if uid not in self.users:
            self.users[uid] = {"id": uid, **defaults}
            insert(self.usercoll, self.users[uid])
        return self.users[uid]

    def save(self):
        for name in FILES:
            data = encode(getattr(self, name))
            if self.saved[name] != data:
                self.db.execute("INSERT OR REPLACE INTO legacy_json VALUES (?,?,1)", (name, data))
                self.saved[name] = data
                self.revision += 1

    def flush(self):
        # The journal is committed with the inbox acknowledgement and outgoing messages first.
        for row in self.db.execute("SELECT name,body FROM legacy_json WHERE pending=1").fetchall():
            replace(self.files[row["name"]], row["body"])
            self.db.execute("UPDATE legacy_json SET pending=0 WHERE name=?", (row["name"],))

    @contextmanager
    def change(self):
        before = self.saved.copy()
        try:
            with transaction(self.db):
                yield
                self.save()
        except BaseException:
            self.saved = before
            for name in FILES:
                setattr(self, name, decode(before[name]))
            self.index()
            raise
        self.flush()


def migrated(db: Connection) -> bool:
    return setting(db, "migration") == "done"
