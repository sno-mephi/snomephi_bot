from sqlite3 import Connection

from sno.domain import Dialog
from sno.sqlite.database import encode
from sno.sqlite.tickets import entry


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

    def active(self, person):
        row = self.db.execute(
            "SELECT * FROM dialogs WHERE student=? OR responder=?", (person, person)
        ).fetchone()
        return Dialog(**row) if row else None

    def for_ticket(self, ticket):
        row = self.db.execute("SELECT * FROM dialogs WHERE ticket=?", (ticket,)).fetchone()
        return Dialog(**row) if row else None

    def start(self, dialog):
        self.db.execute(
            "INSERT INTO dialogs VALUES (?,?,?)", (dialog.ticket, dialog.student, dialog.responder)
        )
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
        dialog = self.active(person)
        if dialog and dialog.responder == person:
            self.db.execute(
                """UPDATE queue SET status='skipped' WHERE status='ready'
                AND chat=? AND ticket=?""",
                (person, dialog.ticket),
            )
            self.finish(dialog.ticket)
        else:
            dialog = None
        rows = self.db.execute(
            """UPDATE cases SET assigned=NULL,
            status=CASE WHEN status='working' THEN 'open' ELSE status END
            WHERE assigned=? AND status<>'closed' RETURNING id""",
            (person,),
        ).fetchall()
        return dialog, [row[0] for row in rows]
