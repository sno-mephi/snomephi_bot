"""Persist the polling cursor together with its batch. Delete each row with its business effects."""

from sqlite3 import Connection, Row

from sno.sqlite.database import encode, set_value, setting, transaction

WEEK = 7 * 86400


class Inbox:
    def __init__(self, db: Connection):
        self.db = db

    def offset(self, now: int) -> int:
        # Telegram may restart numbering after a week without updates.
        if now - int(setting(self.db, "last_update", "0")) >= WEEK:
            return 0
        return int(setting(self.db, "offset", "0"))

    def store(self, batch: list[tuple[int, dict]], now: int):
        with transaction(self.db):
            offset = self.offset(now)
            for chat, raw in batch:
                number = raw["update_id"]
                if type(number) is not int or number < 0:
                    raise ValueError("Invalid Telegram cursor")
                if number < offset:
                    continue
                self.db.execute(
                    """INSERT INTO incoming(update_id,chat,payload,received) VALUES(?,?,?,?)
                       ON CONFLICT(update_id) WHERE failed IS NULL DO NOTHING""",
                    (number, chat, encode(raw), now),
                )
            if batch:
                cursor = max(raw["update_id"] for _, raw in batch) + 1
                if cursor > offset:
                    set_value(self.db, "offset", cursor)
                    set_value(self.db, "last_update", now)
            self.db.execute("DELETE FROM incoming WHERE failed<=?", (now - WEEK,))
            set_value(self.db, "poll", now)

    def next_ready(self, now: int, busy: set[int]) -> Row | None:
        # Never pass a delayed earlier update of the same chat.
        rows = self.db.execute(
            """SELECT i.* FROM incoming i
               WHERE i.failed IS NULL AND i.due<=?
               AND NOT EXISTS (SELECT 1 FROM incoming older
                   WHERE older.chat=i.chat AND older.failed IS NULL AND older.id<i.id)
               ORDER BY i.id LIMIT ?""",
            (now, len(busy) + 1),
        )
        return next((row for row in rows if row["chat"] not in busy), None)

    def pending(self, number: int) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM incoming WHERE update_id=? AND failed IS NULL", (number,)
            ).fetchone()
            is not None
        )

    def complete(self, number: int):
        if not self.db.in_transaction:
            raise RuntimeError("Acknowledgement requires a transaction")
        if not self.db.execute(
            "DELETE FROM incoming WHERE update_id=? AND failed IS NULL", (number,)
        ).rowcount:
            raise RuntimeError("Update already completed")

    def reject(self, row: Row, code: str, now: int, delay: int | None) -> bool:
        # A callback answer or legacy JSON flush may fail *after* the commit.
        updated = self.db.execute(
            """UPDATE incoming SET attempts=attempts+1,error=?,due=?,failed=?
               WHERE id=? AND attempts=? AND failed IS NULL""",
            (code, now + (delay or 0), now if delay is None else None, row["id"], row["attempts"]),
        )
        if updated.rowcount and delay is None and row["chat"] > 0:
            # Failed pause/end commands must not leave the sender in live input.
            self.db.execute("UPDATE people SET state='' WHERE id=? AND state LIKE 'live:%'", (row["chat"],))
        return bool(updated.rowcount)

    def failures(self) -> int:
        return self.db.execute("SELECT count(*) FROM incoming WHERE failed IS NOT NULL").fetchone()[0]
