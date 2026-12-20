import json
from sqlite3 import Connection, Row

from sno.domain import Entry, Status, Ticket, Unavailable
from sno.sqlite.database import encode


def ticket(row: Row | None) -> Ticket:
    if row is None:
        raise Unavailable
    return Ticket(
        row["id"],
        row["person"],
        row["topic"],
        row["alias"],
        Status(row["status"]),
        row["updated"],
        row["assigned"],
    )


def entry(row: Row | None) -> Entry:
    if row is None:
        raise Unavailable
    return Entry(
        row["id"],
        row["ticket"],
        row["author"],
        row["side"],
        json.loads(row["payload"]),
        row["size"],
        row["created"],
    )


class Tickets:
    def __init__(self, db: Connection):
        self.db = db

    def create(self, person, topic, signature, now):
        result = self.db.execute(
            """INSERT INTO cases(person,topic,alias,status,created,updated)
               VALUES (?,?,?,'draft',?,?)""",
            (person, topic, signature, now, now),
        )
        return result.lastrowid

    def sign(self, number, signature):
        self.db.execute("UPDATE cases SET alias=? WHERE id=? AND status='draft'", (signature, number))

    def get(self, number):
        return ticket(self.db.execute("SELECT * FROM cases WHERE id=?", (number,)).fetchone())

    def for_student(self, student, page):
        rows = self.db.execute(
            "SELECT * FROM cases WHERE person=? ORDER BY updated DESC,id DESC LIMIT 9 OFFSET ?",
            (student, page * 8),
        )
        return [ticket(row) for row in rows]

    def inbox(self, page):
        rows = self.db.execute(
            "SELECT * FROM cases WHERE status IN ('open','working') ORDER BY updated,id LIMIT 9 OFFSET ?",
            (page * 8,),
        )
        return [ticket(row) for row in rows]

    def drafts(self, number):
        rows = self.db.execute(
            """SELECT e.*,length(f.content) AS size FROM entries e LEFT JOIN files f ON f.id=e.file
               WHERE e.ticket=? AND e.draft=1 AND e.side='student' ORDER BY e.id""",
            (number,),
        )
        return [entry(row) for row in rows]

    def count(self, number):
        return self.db.execute(
            "SELECT coalesce(max(position),0) FROM history_positions WHERE ticket=?", (number,)
        ).fetchone()[0]

    def position(self, number, entry_id):
        row = self.db.execute(
            "SELECT position FROM history_positions WHERE ticket=? AND entry=?", (number, entry_id)
        ).fetchone()
        if row is None:
            raise Unavailable
        return row[0]

    def page(self, number, offset, limit):
        return list(self.stream(number, offset, offset + limit))

    def published(self, number, entry_id):
        return entry(
            self.db.execute(
                """SELECT e.*,length(f.content) AS size FROM entries e LEFT JOIN files f ON f.id=e.file
               WHERE e.ticket=? AND e.draft=0 AND e.id=?""",
                (number, entry_id),
            ).fetchone()
        )

    def stream(self, number, after, through):
        rows = self.db.execute(
            """SELECT e.*,length(f.content) AS size FROM history_positions h
               JOIN entries e ON e.id=h.entry AND e.ticket=h.ticket
               LEFT JOIN files f ON f.id=e.file
               WHERE h.ticket=? AND e.draft=0 AND h.position>? AND h.position<=?
               ORDER BY h.position""",
            (number, after, through),
        )
        for row in rows:
            yield entry(row)

    def add(self, number, author, side, payload, file, now):
        return self.db.execute(
            "INSERT INTO entries(ticket,author,side,payload,file,created) VALUES (?,?,?,?,?,?)",
            (number, author, side, encode(payload), file, now),
        ).lastrowid

    def discard(self, number):
        self.db.execute("DELETE FROM entries WHERE ticket=? AND draft=1 AND side='student'", (number,))
        self.db.execute("DELETE FROM cases WHERE id=? AND status='draft'", (number,))

    def change_part(self, entry_id, payload, file):
        self.db.execute(
            """UPDATE entries SET payload=?,file=coalesce(?,file)
                           WHERE id=? AND draft=1 AND side='student'""",
            (encode(payload), file, entry_id),
        )

    def remove_part(self, entry_id):
        self.db.execute("DELETE FROM entries WHERE id=? AND draft=1 AND side='student'", (entry_id,))

    def submit(self, number, now):
        self.db.execute("UPDATE cases SET status='open',updated=? WHERE id=?", (now, number))
        self.db.execute(
            "UPDATE entries SET draft=0,created=? WHERE ticket=? AND side='student' AND draft=1",
            (now, number),
        )

    def pending_reply(self, entry_id, author):
        return entry(
            self.db.execute(
                "SELECT *,NULL AS size FROM entries WHERE id=? AND draft=1 AND author=? AND side='team'",
                (entry_id, author),
            ).fetchone()
        )

    def drop_reply(self, entry_id):
        self.db.execute("DELETE FROM entries WHERE id=?", (entry_id,))

    def confirm_reply(self, entry_id, now):
        self.db.execute("UPDATE entries SET draft=0,created=? WHERE id=?", (now, entry_id))

    def change_status(self, number, status, now, assigned):
        self.db.execute(
            "UPDATE cases SET status=?,updated=?,assigned=? WHERE id=?", (status, now, assigned, number)
        )
