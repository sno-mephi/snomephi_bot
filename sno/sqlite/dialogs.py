from sqlite3 import Connection

from sno.domain import Dialog
from sno.sqlite.database import encode
from sno.sqlite.tickets import entry

WITH_VERSION = """SELECT d.*,coalesce(v.version,0) AS version
                  FROM dialogs d LEFT JOIN dialog_versions v ON v.ticket=d.ticket"""


class Dialogs:
    def __init__(self, db: Connection):
        self.db = db

    def invite(self, member, ticket, expires):
        self.db.execute("INSERT OR REPLACE INTO invitations VALUES (?,?,?)", (member, ticket, expires))

    def invited(self, member, now):
        row = self.db.execute(
            "SELECT ticket FROM invitations WHERE member=? AND expires>?", (member, now)
        ).fetchone()
        return row[0] if row else None

    def page(self, person, offset, limit):
        rows = self.db.execute(
            WITH_VERSION
            + """ JOIN cases c ON c.id=d.ticket
               WHERE d.student=? OR d.responder=? ORDER BY c.updated DESC,d.ticket DESC
               LIMIT ? OFFSET ?""",
            (person, person, limit, offset),
        )
        return [Dialog(**row) for row in rows]

    def allow_undo(self, ticket, actor, token, now, expires):
        self.db.execute("DELETE FROM dialog_undo WHERE expires<=?", (now,))
        self.db.execute("INSERT INTO dialog_undo VALUES (?,?,?,?)", (ticket, actor, token, expires))

    def recent_close(self, actor, now):
        row = self.db.execute(
            "SELECT ticket,token FROM dialog_undo WHERE actor=? AND expires>? ORDER BY expires DESC,token DESC LIMIT 1",
            (actor, now),
        ).fetchone()
        return (row["ticket"], row["token"]) if row else None

    def consume_undo(self, ticket, actor, token, now):
        return bool(
            self.db.execute(
                "DELETE FROM dialog_undo WHERE ticket=? AND actor=? AND token=? AND expires>?",
                (ticket, actor, token, now),
            ).rowcount
        )

    def for_ticket(self, ticket):
        row = self.db.execute(WITH_VERSION + " WHERE d.ticket=?", (ticket,)).fetchone()
        return Dialog(**row) if row else None

    def start(self, dialog):
        self.db.execute(
            "INSERT INTO dialogs VALUES (?,?,?)",
            (dialog.ticket, dialog.student, dialog.responder),
        )
        self.db.execute("INSERT INTO dialog_versions VALUES (?,?)", (dialog.ticket, dialog.version))
        self.db.execute("DELETE FROM invitations WHERE ticket=?", (dialog.ticket,))

    def finish(self, ticket):
        self.db.execute("DELETE FROM dialogs WHERE ticket=?", (ticket,))
        # Never clear a participant's unrelated editor or draft state.
        self.db.execute(
            "UPDATE people SET state='' WHERE state LIKE ? OR state LIKE ?",
            (f"live:{ticket}:%", f"held:{ticket}:%"),
        )
        self.db.execute("DELETE FROM entries WHERE ticket=? AND side='held'", (ticket,))

    def held(self, ticket, author):
        rows = self.db.execute(
            """SELECT e.*,length(f.content) AS size FROM entries e LEFT JOIN files f ON f.id=e.file
                                 WHERE ticket=? AND author=? AND side='held' ORDER BY e.id""",
            (ticket, author),
        )
        return [entry(row) for row in rows]

    def clear(self, ticket, author):
        self.db.execute("DELETE FROM entries WHERE ticket=? AND author=? AND side='held'", (ticket, author))

    def release(self, dialog, author, now):
        side = "student" if author == dialog.student else "team"
        self.db.execute(
            """UPDATE entries SET side=?,draft=0,created=? WHERE ticket=? AND author=? AND side='held'""",
            (side, now, dialog.ticket, author),
        )
        self.db.execute("UPDATE cases SET updated=? WHERE id=?", (now, dialog.ticket))

    def record(self, dialog, author, payload, file, now):
        side = "student" if author == dialog.student else "team"
        self.db.execute(
            """INSERT INTO entries(ticket,author,side,payload,file,created,draft)
                        VALUES (?,?,?,?,?,?,0)""",
            (dialog.ticket, author, side, encode(payload), file, now),
        )
        self.db.execute("UPDATE cases SET updated=? WHERE id=?", (now, dialog.ticket))

    def responders(self):
        return {
            r[0]
            for r in self.db.execute("""SELECT responder FROM dialogs
            UNION SELECT member FROM invitations
            UNION SELECT assigned FROM cases WHERE assigned IS NOT NULL AND status<>'closed'""")
        }

    def release_responder(self, person):
        """Keep the conversation history. Remove undelivered private copies and stale replies."""
        self.db.execute("DELETE FROM invitations WHERE member=?", (person,))
        self.db.execute("DELETE FROM entries WHERE author=? AND draft=1 AND side='team'", (person,))
        dialogs = [Dialog(**row) for row in self.db.execute(WITH_VERSION + " WHERE d.responder=?", (person,))]
        self.db.execute(
            "DELETE FROM dialog_undo WHERE ticket IN (SELECT id FROM cases WHERE assigned=?)", (person,)
        )
        for dialog in dialogs:
            self.db.execute(
                """UPDATE queue SET status='skipped' WHERE status='ready'
                AND chat=? AND ticket=?""",
                (person, dialog.ticket),
            )
            self.finish(dialog.ticket)
        rows = self.db.execute(
            """UPDATE cases SET assigned=NULL,
            status=CASE WHEN status='working' THEN 'open' ELSE status END
            WHERE assigned=? AND status<>'closed' RETURNING id""",
            (person,),
        ).fetchall()
        return dialogs, [row[0] for row in rows]
