"""The three original collections, with atomic file replacement and crash recovery."""

import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection

from sno.sqlite.database import encode, setting, transaction

FOLDER = "db_rollback"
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
    def __init__(self, db: Connection, directory: Path, owner: int, snapshot: dict[str, str] | None = None):
        self.db = db
        self.returning = snapshot is not None or setting(db, "bridge_return") == "1"
        self.folder = directory / (FOLDER if self.returning else "db_test")
        self.folder.mkdir(exist_ok=True, mode=0o700)
        self.files = {name: self.folder / (name + ".json") for name in FILES}
        self.saved: dict[str, str] = {}
        self.revision = 0
        if snapshot is not None:
            # The caller publishes this journal and the mode flag in one transaction.
            if not db.in_transaction:
                raise RuntimeError("Rollback requires a transaction")
            for name in FILES:
                setattr(self, name, decode(snapshot[name]))
            self.index()
            self.saved = snapshot.copy()
            db.executemany("INSERT OR REPLACE INTO legacy_json VALUES (?,?,0)", snapshot.items())
            return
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
            if previous and (self.returning or previous["pending"] or not path.exists()):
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
        duplicates = []
        for key, record in self.usercoll.items():
            uid = int(record["id"])
            if uid not in self.users:
                self.users[uid] = record
                continue
            # A second registration can leave a strict subset of the full profile.
            # Never guess between different permissions, names or subscription choices.
            existing = self.users[uid]
            if uid <= 0 or existing.get("access_level") != record.get("access_level"):
                raise ValueError("Conflicting legacy identities")
            if not (existing.items() <= record.items() or record.items() <= existing.items()):
                raise ValueError("Conflicting legacy profiles")
            existing.update(record)
            duplicates.append(key)
        for key in duplicates:
            del self.usercoll[key]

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
