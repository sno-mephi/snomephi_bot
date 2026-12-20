"""Track chats that might have a Telegram override, even across a crash or role change."""

from sqlite3 import Connection


class CommandScopes:
    def __init__(self, db: Connection):
        self.db = db

    def candidates(self, admins: set[int]):
        # Most people use the global private menu. Only inspect exceptions.
        params = ",".join("?" for _ in admins) or "NULL"
        return self.db.execute(
            f"""
            WITH users AS (
                SELECT id FROM people WHERE state <> ''
                UNION SELECT person FROM staff WHERE roles<>0
                UNION SELECT student FROM dialogs
                UNION SELECT responder FROM dialogs
                UNION SELECT person FROM command_scopes
                UNION SELECT id FROM people WHERE id IN ({params})
            )
            SELECT p.id,p.state,d.ticket IS NOT NULL AS dialog, s.person IS NOT NULL AS managed,
                   coalesce(staff.roles,0) AS roles
            FROM users u JOIN people p ON p.id=u.id
            LEFT JOIN dialogs d ON d.student=u.id OR d.responder=u.id
            LEFT JOIN staff ON staff.person=u.id
            LEFT JOIN command_scopes s ON s.person=u.id
            WHERE p.blocked=0
        """,
            tuple(admins),
        ).fetchall()

    def track(self, person: int):
        self.db.execute("INSERT OR IGNORE INTO command_scopes(person) VALUES (?)", (person,))

    def forget(self, person: int):
        self.db.execute("DELETE FROM command_scopes WHERE person=?", (person,))
