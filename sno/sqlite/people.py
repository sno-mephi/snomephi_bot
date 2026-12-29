from sqlite3 import Connection

from sno.domain import Unavailable
from sno.sqlite.database import setting


class People:
    def __init__(self, db: Connection):
        self.db = db

    def registered(self, user: int):
        return bool(self.db.execute("SELECT 1 FROM people WHERE id=? AND blocked=0", (user,)).fetchone())

    def start(self, user, now):
        existing = self.db.execute(
            "UPDATE people SET blocked=0 WHERE id=? RETURNING state", (user,)
        ).fetchone()
        if existing is not None:
            return existing["state"]

        # Registration and defaults share the incoming update's transaction.
        # An empty selection on an existing profile is a valid opt-out.
        self.db.execute("INSERT INTO people(id,created,alias) VALUES (?,?,NULL)", (user, now))
        self.db.execute("INSERT INTO subscriptions(person,topic) SELECT ?,id FROM topics", (user,))
        return ""

    def save_state(self, user, state):
        self.db.execute("UPDATE people SET state=? WHERE id=?", (state, user))

    def alias(self, user):
        return self.db.execute("SELECT alias FROM people WHERE id=?", (user,)).fetchone()[0]

    def sign_as(self, user, alias):
        self.db.execute("UPDATE people SET alias=? WHERE id=?", (alias, user))

    def topics(self, user):
        return self.db.execute(
            """SELECT t.id,t.title,s.person FROM topics t
            LEFT JOIN subscriptions s ON s.topic=t.id AND s.person=? ORDER BY t.id""",
            (user,),
        ).fetchall()

    def add_topic(self, title):
        self.db.execute("INSERT INTO topics(title) VALUES (?)", (title,))

    def mute(self, user):
        return self.db.execute("DELETE FROM subscriptions WHERE person=? RETURNING topic", (user,)).fetchall()

    def toggle(self, user, topic):
        row = self.db.execute("SELECT title FROM topics WHERE id=?", (topic,)).fetchone()
        if not row:
            raise Unavailable
        deleted = self.db.execute("DELETE FROM subscriptions WHERE person=? AND topic=?", (user, topic))
        if not deleted.rowcount:
            self.db.execute("INSERT INTO subscriptions VALUES (?,?)", (user, topic))
        return row[0], not deleted.rowcount

    def audience(self):
        return self.db.execute("""SELECT t.title,count(p.id) FROM topics t
            LEFT JOIN subscriptions s ON t.id=s.topic LEFT JOIN people p ON s.person=p.id AND p.blocked=0
            GROUP BY t.id ORDER BY t.id""").fetchall()

    def dashboard(self):
        totals = self.db.execute("""SELECT
            (SELECT count(*) FROM people),
            (SELECT count(*) FROM cases WHERE status IN ('open','working')),
            (SELECT count(*) FROM queue WHERE status='failed' AND post IS NULL)""").fetchone()
        return (*totals, setting(self.db, "backup"))

    def guard_other_dialog(self, user: int, ticket: int):
        # A reply after an unrelated incoming ticket must go through review.
        row = self.db.execute("SELECT state FROM people WHERE id=?", (user,)).fetchone()
        if row and row["state"].startswith("live:"):
            current = int(row["state"].split(":")[1])
            if current != ticket:
                self.save_state(user, f"live:{current}:0")

    def in_dialog(self, user, ticket, now):
        row = self.db.execute("SELECT state FROM people WHERE id=?", (user,)).fetchone()
        prefix = f"live:{ticket}:"
        return bool(row and row[0].startswith(prefix) and int(row[0][len(prefix) :]) > now)
