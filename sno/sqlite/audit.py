"""Metadata of selected actions. The caller commits this with the action it describes."""

import datetime as dt
from sqlite3 import Connection

from sno.presentation import MOSCOW


def record(
    db: Connection,
    occurred: int,
    actor: int | None,
    action: str,
    target: int | None = None,
    *,
    outcome: str = "ok",
    detail: str = "",
):
    db.execute(
        "INSERT INTO audit_events(occurred,actor,action,target,outcome,detail) VALUES (?,?,?,?,?,?)",
        (occurred, actor, action, target, outcome, detail),
    )


def activity(db: Connection, occurred: int, actor: int):
    day = dt.datetime.fromtimestamp(occurred, MOSCOW).date().isoformat()
    db.execute("INSERT OR IGNORE INTO daily_activity VALUES (?,?)", (day, actor))
