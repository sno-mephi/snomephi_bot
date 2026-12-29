import json
from sqlite3 import Connection

from sno.sqlite.database import encode


class Outbox:
    def __init__(self, db: Connection):
        self.db = db

    def enqueue(self, chat, method, params, ticket=None, post=None):
        self.db.execute(
            """INSERT INTO queue(chat,method,payload,ticket,post,due)
                           VALUES (?,?,?,?,?,0)""",
            (chat, method, encode(params), ticket, post),
        )

    def broadcast(self, recipients, method, params, post=None):
        data = encode(params)
        self.db.executemany(
            "INSERT INTO queue(chat,method,payload,post,due) VALUES (?,?,?,?,0)",
            ((chat, method, data, post) for chat in recipients),
        )

    def show(self, chat, body, after, source, *, history=None, profile=None, moderator_only=False):
        # A burst of attachments or taps needs just the last pending screen.
        self.db.execute(
            "UPDATE queue SET status='skipped' WHERE chat=? AND method='screen' AND status='ready'",
            (chat,),
        )
        screen = {"body": body, "after": after, "source": source}
        if moderator_only:
            screen["moderator_only"] = True
        if history is not None:
            screen["history"] = history
        if profile is not None:
            screen["profile"] = profile
        self.enqueue(chat, "screen", screen)

    def export(self, chat: int, ticket: int, through: int):
        if not self.db.execute(
            "SELECT 1 FROM queue WHERE chat=? AND ticket=? AND method='export' AND status='ready'",
            (chat, ticket),
        ).fetchone():
            self.enqueue(chat, "export", {"through": through, "after": 0, "part": 1}, ticket)

    def report(self, chat: int, params: dict) -> bool:
        if self.db.execute(
            "SELECT 1 FROM queue WHERE chat=? AND method='report' AND status='ready'", (chat,)
        ).fetchone():
            return False
        self.enqueue(chat, "report", params)
        return True

    def continue_export(self, job: int, params: dict, after: int):
        self.db.execute(
            "UPDATE queue SET payload=?,attempts=0,error=NULL,due=0 WHERE id=?",
            (encode({**params, "after": after, "part": params["part"] + 1}), job),
        )

    def visible_screen(self, chat):
        row = self.db.execute(
            """SELECT message,payload FROM queue WHERE chat=? AND status='done' AND method='screen'
               ORDER BY id DESC LIMIT 1""",
            (chat,),
        ).fetchone()
        if row:
            return row["message"], json.loads(row["payload"])["body"]
        return None, None

    def original_menu(self, chat, message):
        """Recognize a navigable text menu sent before screens were introduced."""
        row = self.db.execute(
            """SELECT payload FROM queue WHERE chat=? AND message=? AND status='done'
               AND method='sendMessage' AND ticket IS NULL AND post IS NULL""",
            (chat, message),
        ).fetchone()
        if not row:
            return False
        markup = json.loads(row[0]).get("reply_markup", {})
        return any(
            "callback_data" in button for group in markup.get("inline_keyboard", []) for button in group
        )

    def ticket_for_reply(self, chat, message):
        row = self.db.execute(
            "SELECT ticket FROM queue WHERE chat=? AND message=? AND ticket IS NOT NULL", (chat, message)
        ).fetchone()
        return row[0] if row else None

    def card(self, chat, ticket):
        row = self.db.execute(
            """SELECT message FROM queue WHERE chat=? AND ticket=? AND status='done'
               AND method NOT IN ('history','attachment','export') AND message IS NOT NULL AND json_type(payload,'$.reply_markup')='object'
               ORDER BY id LIMIT 1""",
            (chat, ticket),
        ).fetchone()
        return row[0] if row else None

    def failed(self, ticket, chat):
        return (
            self.db.execute(
                "SELECT 1 FROM queue WHERE ticket=? AND chat=? AND status='failed' AND method NOT IN ('history','attachment','export')",
                (ticket, chat),
            ).fetchone()
            is not None
        )

    def totals(self, post):
        return dict(
            self.db.execute("SELECT status,count(*) FROM queue WHERE post=? GROUP BY status", (post,))
        )

    def ready(self, now):
        return self.db.execute(
            """SELECT q.* FROM queue q WHERE q.status='ready' AND q.due<=?
                    AND NOT EXISTS (SELECT 1 FROM queue earlier WHERE earlier.chat=q.chat
                        AND earlier.status='ready' AND earlier.id<q.id)
                    ORDER BY q.post IS NOT NULL,q.id LIMIT 30""",
            (now,),
        ).fetchall()

    def subscribed(self, post, chat):
        return (
            self.db.execute(
                "SELECT 1 FROM post_recipients WHERE post=? AND person=?",
                (post, chat),
            ).fetchone()
            is not None
        )

    def skip(self, job):
        self.db.execute("UPDATE queue SET status='skipped' WHERE id=?", (job,))

    def complete(self, job, message):
        self.db.execute(
            """UPDATE queue SET status='done',message=?,error=NULL,
               payload=CASE WHEN method IN ('history','attachment') THEN '{}' ELSE payload END
               WHERE id=?""",
            (message, job),
        )

    def reject(self, job, status, due, code):
        self.db.execute(
            """UPDATE queue SET attempts=attempts+1,status=?,due=?,error=? WHERE id=? AND status='ready'""",
            (status, due, str(code), job["id"]),
        )
        if code == 403 and job["chat"] > 0:
            self.db.execute("UPDATE people SET blocked=1 WHERE id=?", (job["chat"],))
