"""One portable SQLite database for conversations, files and delivery state."""

import contextlib
import gzip
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from sno.domain import TOPIC_LIMIT

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS people(
    id INTEGER PRIMARY KEY, alias TEXT DEFAULT '', state TEXT DEFAULT '',
    created INTEGER NOT NULL, blocked INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS people_active_state ON people(id) WHERE state <> '';
CREATE TABLE IF NOT EXISTS staff(
    person INTEGER PRIMARY KEY, roles INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS role_changes(
    id INTEGER PRIMARY KEY, actor INTEGER NOT NULL, person INTEGER NOT NULL,
    previous INTEGER NOT NULL, current INTEGER NOT NULL, created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS role_changes_created ON role_changes(created);
CREATE TABLE IF NOT EXISTS audit_events(
    id INTEGER PRIMARY KEY,
    occurred INTEGER NOT NULL,
    actor INTEGER,
    action TEXT NOT NULL,
    target INTEGER,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_events_occurred ON audit_events(occurred,id);
CREATE INDEX IF NOT EXISTS audit_events_action ON audit_events(action,occurred);
CREATE TABLE IF NOT EXISTS daily_activity(
    day TEXT NOT NULL, person INTEGER NOT NULL, PRIMARY KEY(day,person)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS role_links(
    token TEXT PRIMARY KEY, issuer INTEGER NOT NULL, role INTEGER NOT NULL,
    UNIQUE(issuer,role));
CREATE TABLE IF NOT EXISTS role_requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT, person INTEGER NOT NULL UNIQUE,
    token TEXT NOT NULL REFERENCES role_links ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS old_keyboards(
    person INTEGER PRIMARY KEY REFERENCES people ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS command_scopes(
    person INTEGER PRIMARY KEY REFERENCES people ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS topics(
    id INTEGER PRIMARY KEY, title TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS subscriptions(
    person INTEGER REFERENCES people, topic INTEGER REFERENCES topics,
    PRIMARY KEY(person,topic));
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS cases(
    id INTEGER PRIMARY KEY AUTOINCREMENT, person INTEGER NOT NULL REFERENCES people,
    topic TEXT NOT NULL, alias TEXT NOT NULL, status TEXT NOT NULL,
    created INTEGER NOT NULL, updated INTEGER NOT NULL, assigned INTEGER);
CREATE INDEX IF NOT EXISTS cases_person ON cases(person,updated);
CREATE TABLE IF NOT EXISTS dialog_undo(
    ticket INTEGER PRIMARY KEY REFERENCES cases ON DELETE CASCADE,
    actor INTEGER NOT NULL, token INTEGER NOT NULL, expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS dialog_undo_expiry ON dialog_undo(expires);
CREATE TABLE IF NOT EXISTS invitations(
    member INTEGER PRIMARY KEY, ticket INTEGER NOT NULL REFERENCES cases ON DELETE CASCADE,
    expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS entries(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ticket INTEGER REFERENCES cases, author INTEGER NOT NULL,
    side TEXT NOT NULL, payload TEXT NOT NULL, file INTEGER REFERENCES files,
    created INTEGER NOT NULL, draft INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS entries_ticket ON entries(ticket,draft);
CREATE TABLE IF NOT EXISTS history_positions(
    ticket INTEGER NOT NULL REFERENCES cases,
    position INTEGER NOT NULL,
    entry INTEGER NOT NULL UNIQUE REFERENCES entries ON DELETE CASCADE,
    PRIMARY KEY(ticket,position)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS posts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, author INTEGER NOT NULL,
    payload TEXT NOT NULL, file INTEGER REFERENCES files, buttons TEXT DEFAULT '[]',
    status TEXT DEFAULT 'draft', due INTEGER, published INTEGER);
CREATE TABLE IF NOT EXISTS post_reviews(
    id INTEGER PRIMARY KEY AUTOINCREMENT, post INTEGER UNIQUE NOT NULL REFERENCES posts ON DELETE CASCADE,
    submitted INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS post_topics(
    post INTEGER NOT NULL REFERENCES posts ON DELETE CASCADE,
    topic INTEGER NOT NULL REFERENCES topics,
    PRIMARY KEY(post,topic));
CREATE INDEX IF NOT EXISTS subscriptions_topic ON subscriptions(topic,person);
CREATE VIEW IF NOT EXISTS post_recipients AS
    SELECT DISTINCT pt.post, s.person FROM post_topics pt
    JOIN subscriptions s ON s.topic=pt.topic
    JOIN people p ON p.id=s.person WHERE p.blocked=0;
CREATE TABLE IF NOT EXISTS incoming(
    id INTEGER PRIMARY KEY AUTOINCREMENT, update_id INTEGER NOT NULL,
    chat INTEGER NOT NULL, payload TEXT NOT NULL, received INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0,
    error TEXT, failed INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS incoming_update ON incoming(update_id) WHERE failed IS NULL;
CREATE INDEX IF NOT EXISTS incoming_ready ON incoming(id) WHERE failed IS NULL;
CREATE INDEX IF NOT EXISTS incoming_chat ON incoming(chat,id) WHERE failed IS NULL;
CREATE INDEX IF NOT EXISTS incoming_failed ON incoming(failed) WHERE failed IS NOT NULL;
CREATE TABLE IF NOT EXISTS queue(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
    method TEXT NOT NULL, payload TEXT NOT NULL, ticket INTEGER REFERENCES cases,
    post INTEGER REFERENCES posts, due INTEGER NOT NULL, attempts INTEGER DEFAULT 0,
    status TEXT DEFAULT 'ready', message INTEGER, error TEXT,
    UNIQUE(post,chat));
CREATE INDEX IF NOT EXISTS queue_due ON queue(status,due,id);
CREATE INDEX IF NOT EXISTS queue_reference ON queue(chat,message);
CREATE INDEX IF NOT EXISTS queue_chat ON queue(chat,status,id);
CREATE INDEX IF NOT EXISTS queue_ticket ON queue(chat,ticket,method,status,id);
CREATE INDEX IF NOT EXISTS queue_screen ON queue(chat,id) WHERE method='screen' AND status='done';
CREATE INDEX IF NOT EXISTS entries_file ON entries(file);
CREATE INDEX IF NOT EXISTS posts_file ON posts(file);
"""
TOPICS = (
    "Афиша недели",
    "Кружки и проекты",
    "Конференции",
    "Конкурсы и гранты",
    "Олимпиады",
    "Лекции и школы",
    "Математика",
    "Инженерия",
    "IT",
    "Естественные науки",
)
# Existing databases may already use IDs above 10 for imported or custom topics.
EXTRA_TOPICS = (
    "Образовательные мероприятия",
    "Научно-популярные мероприятия",
    "Экскурсии",
    "Научные семинары",
    "Стажировки",
    "Стипендии",
    "Хакатоны",
    "Лаборатории",
    "Научные статьи",
    "Вакансии",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def connect(path):
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextlib.contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        # SQLite may already have rolled back after an I/O error.
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def initialize_history(db):
    # Draft IDs predate publication. Assign a permanent position only upon confirmation.
    if not setting(db, "history_index"):
        db.execute("""INSERT INTO history_positions(ticket,position,entry)
            SELECT ticket,row_number() OVER (PARTITION BY ticket ORDER BY created,id),id
            FROM entries WHERE draft=0""")
        set_value(db, "history_index", 1)
    for name, event, condition in (
        ("record", "INSERT", "NEW.draft=0"),
        ("confirm", "UPDATE OF draft", "OLD.draft=1 AND NEW.draft=0"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS history_{name}
            AFTER {event} ON entries WHEN {condition}
            BEGIN
                INSERT INTO history_positions(ticket,position,entry)
                SELECT NEW.ticket,coalesce(max(position),0)+1,NEW.id
                FROM history_positions WHERE ticket=NEW.ticket;
            END""")


def initialize_topics(db):
    db.executemany("INSERT OR IGNORE INTO topics(id,title) VALUES (?,?)", enumerate(TOPICS, 1))
    titles = [row[0].strip().casefold() for row in db.execute("SELECT title FROM topics")]
    missing = [title for title in EXTRA_TOPICS if title.casefold() not in titles]
    available = max(0, TOPIC_LIMIT - len(titles))
    db.executemany("INSERT INTO topics(title) VALUES (?)", ((title,) for title in missing[:available]))


def initialize_dialogs(db):
    # Old installations enforced one ticket per person with two UNIQUE constraints.
    single = any(row["unique"] for row in db.execute("PRAGMA index_list(dialogs)"))
    if single:
        db.execute("ALTER TABLE dialogs RENAME TO single_dialogs")
    db.execute("""CREATE TABLE IF NOT EXISTS dialogs(
        ticket INTEGER PRIMARY KEY REFERENCES cases,
        student INTEGER NOT NULL REFERENCES people,
        responder INTEGER NOT NULL REFERENCES people,
        CHECK(student<>responder))""")
    if single:
        db.execute("""INSERT INTO dialogs(ticket,student,responder)
                      SELECT ticket,student,responder FROM single_dialogs""")
        db.execute("DROP TABLE single_dialogs")
        db.execute("""INSERT OR IGNORE INTO old_keyboards
                      SELECT student FROM dialogs UNION SELECT responder FROM dialogs""")
    # Keep the three original columns readable by the previous image during a deployment rollback.
    db.execute("""CREATE TABLE IF NOT EXISTS dialog_versions(
        ticket INTEGER PRIMARY KEY REFERENCES dialogs ON DELETE CASCADE, version INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS dialogs_student ON dialogs(student)")
    db.execute("CREATE INDEX IF NOT EXISTS dialogs_responder ON dialogs(responder)")


def initialize(db, bot_id, team_id):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    with transaction(db):
        db.execute("INSERT OR IGNORE INTO meta VALUES ('reporting_since',?)", (str(int(time.time())),))
        for key, value in (("bot", bot_id), ("team", team_id)):
            db.execute("INSERT OR IGNORE INTO meta VALUES (?,?)", (key, str(value)))
            if setting(db, key) != str(value):
                raise ValueError(f"Database belongs to a different {key}")
        initialize_dialogs(db)
        initialize_history(db)
        initialize_topics(db)
        if any(column["name"] == "topic" for column in db.execute("PRAGMA table_info(posts)")):
            db.execute(
                "INSERT INTO post_topics(post,topic) SELECT id,topic FROM posts WHERE topic IS NOT NULL"
            )
            db.execute("ALTER TABLE posts DROP COLUMN topic")
        for table, event in (
            ("entries", "DELETE"),
            ("entries", "UPDATE"),
            ("posts", "DELETE"),
            ("posts", "UPDATE"),
        ):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS clean_{table}_{event}
                           AFTER {event} ON {table} WHEN OLD.file IS NOT NULL
                           BEGIN
                               DELETE FROM files WHERE id=OLD.file
                               AND NOT EXISTS (SELECT 1 FROM entries WHERE file=OLD.file)
                               AND NOT EXISTS (SELECT 1 FROM posts WHERE file=OLD.file);
                           END""")


def setting(db, key, default=""):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_value(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))


def check(path):
    with contextlib.closing(connect(path)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite foreign key check failed")
        if not setting(db, "bot"):
            raise ValueError("Unknown database")


def backup(directory, keep=7):
    dest = directory / "backups"
    dest.mkdir(mode=0o700, exist_ok=True)
    name = time.strftime("sno-%Y%m%d-%H%M%S", time.gmtime()) + f"-{time.time_ns()}"
    archive = dest / (name + ".sqlite.gz")
    with tempfile.TemporaryDirectory(dir=dest) as folder:
        snapshot = Path(folder) / "snapshot"
        with (
            contextlib.closing(connect(directory / "sno.sqlite")) as db,
            contextlib.closing(connect(snapshot)) as target,
        ):
            db.backup(target, pages=256)
        check(snapshot)
        packed = Path(folder) / "packed"
        with snapshot.open("rb") as source, gzip.open(packed, "wb", compresslevel=2) as out:
            shutil.copyfileobj(source, out)
        with packed.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(packed, archive)
    archives = (
        path
        for path in dest.glob("sno-*.sqlite.gz")
        if re.fullmatch(r"sno-\d{8}-\d{6}(?:-\d+)?\.sqlite\.gz", path.name)
    )
    for old in sorted(archives, reverse=True)[keep:]:
        old.unlink(missing_ok=True)
    return archive


def restore(archive, directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "sno.sqlite"
    if any(directory.glob("sno.sqlite*")):
        raise FileExistsError("Use an empty directory for restore")
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        temp = Path(folder) / "restored"
        with gzip.open(archive, "rb") as source, temp.open("xb") as out:
            shutil.copyfileobj(source, out)
        check(temp)
        os.link(temp, target)
    return target


if __name__ == "__main__":
    import argparse

    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "restore", "check"])
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    if args.action == "restore":
        if not args.archive:
            parser.error("--archive required")
        print(restore(args.archive, args.data))
    elif not (args.data / "sno.sqlite").is_file():
        parser.error("Database missing")
    elif args.action == "check":
        check(args.data / "sno.sqlite")
        print("ok")
    else:
        print(backup(args.data))
