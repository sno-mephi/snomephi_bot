"""Durable staff directory. An explicit revocation also overrides the initial import."""

import json
import secrets
from sqlite3 import Connection

from sno.application.access import Access, Member, Role
from sno.domain import Unavailable
from sno.sqlite.database import setting

PAGE = 7
LEGACY_STAFF = Role.EDITOR | Role.MODERATOR


class Directory:
    def __init__(self, db: Connection, owner: int):
        self.db = db
        self.owner = owner

    def seed(self, admins: set[int]):
        self.import_roles(admins, Role.ADMIN)
        imported = set(json.loads(setting(self.db, "legacy_editors", "[]")))
        self.import_roles(imported, LEGACY_STAFF)
        # Upgrade only untouched automatic grants from an earlier migration.
        self.db.executemany(
            """UPDATE staff SET roles=?,version=version+1 WHERE person=? AND version=1 AND roles=?
               AND NOT EXISTS(SELECT 1 FROM role_changes WHERE person=staff.person)""",
            ((int(LEGACY_STAFF), uid, int(Role.EDITOR)) for uid in imported if uid != self.owner),
        )

    def import_roles(self, people: set[int], role: Role):
        # Even a profile without permissions has a version after the first manual decision.
        self.db.executemany(
            """INSERT INTO staff(person,roles,version) VALUES (?,?,1)
               ON CONFLICT(person) DO UPDATE SET roles=excluded.roles,version=1 WHERE staff.version=0""",
            ((person, int(role)) for person in people if person != self.owner),
        )

    def member(self, person: int) -> Member:
        row = self.db.execute("SELECT roles,version,label FROM staff WHERE person=?", (person,)).fetchone()
        roles, version, label = row or (0, 0, "")
        if not label:
            alias = self.db.execute("SELECT alias FROM people WHERE id=?", (person,)).fetchone()
            label = alias[0] if alias else None
        return Member(
            person,
            label or f"Пользователь {person}",
            Role.OWNER if person == self.owner else Role(roles),
            version,
        )

    def identify(self, person: int, label: str):
        self.db.execute(
            """INSERT INTO staff(person,label) VALUES (?,?)
            ON CONFLICT(person) DO UPDATE SET label=excluded.label WHERE staff.label<>excluded.label""",
            (person, " ".join(label.split())[:180]),
        )

    def list(self, page: int):
        rows = self.db.execute(
            """SELECT person FROM staff WHERE roles<>0 AND person<>?
                        ORDER BY label,person LIMIT ? OFFSET ?""",
            (self.owner, PAGE + 1, PAGE * page),
        )
        return [self.member(row[0]) for row in rows]

    def ids(self, permission: Role) -> set[int]:
        return {self.owner} | {
            r[0]
            for r in self.db.execute("SELECT person,roles FROM staff WHERE roles<>0")
            if Access(Role(r[1])).allows(permission)
        }

    def update(self, actor: int, before: Member, roles: Role, now: int):
        self.db.execute(
            """INSERT INTO staff(person,roles,version) VALUES (?,?,1)
                       ON CONFLICT(person) DO UPDATE SET roles=excluded.roles,version=version+1""",
            (before.person, int(roles)),
        )
        self.db.execute(
            "INSERT INTO role_changes(actor,person,previous,current,created) VALUES (?,?,?,?,?)",
            (actor, before.person, int(before.roles), int(roles), now),
        )
        self.db.execute("DELETE FROM role_requests WHERE person=?", (before.person,))
        previous = Access(before.roles)
        if previous.loses(Role.ADMIN, roles):
            self.db.execute("DELETE FROM role_links WHERE issuer=?", (before.person,))
        if previous.loses(Role.EDITOR, roles):
            self.db.execute(
                "UPDATE posts SET status='draft',due=NULL WHERE author=? AND status='scheduled'",
                (before.person,),
            )
        if previous.loses(Role.AUTHOR, roles):
            self.db.execute(
                "DELETE FROM post_reviews WHERE post IN (SELECT id FROM posts WHERE author=?)",
                (before.person,),
            )

    def changes(self, page: int):
        return self.db.execute(
            "SELECT * FROM role_changes ORDER BY id DESC LIMIT ? OFFSET ?", (PAGE + 1, PAGE * page)
        ).fetchall()

    def link(self, issuer: int, role: Role) -> str:
        self.db.execute(
            "INSERT OR IGNORE INTO role_links(token,issuer,role) VALUES (?,?,?)",
            (secrets.token_urlsafe(18), issuer, int(role)),
        )
        return self.db.execute(
            "SELECT token FROM role_links WHERE issuer=? AND role=?", (issuer, int(role))
        ).fetchone()[0]

    def invitation(self, token: str):
        row = self.db.execute("SELECT issuer,role FROM role_links WHERE token=?", (token,)).fetchone()
        if not row:
            raise Unavailable
        return row[0], Role(row[1])

    def request(self, person: int, token: str):
        result = self.db.execute(
            "INSERT OR IGNORE INTO role_requests(person,token) VALUES (?,?)", (person, token)
        )
        return result.lastrowid if result.rowcount else None

    def pending(self):
        return self.db.execute("SELECT count(*) FROM role_requests").fetchone()[0]

    def requests(self, page: int):
        return self.db.execute(
            """SELECT r.id,r.person,l.issuer,l.role FROM role_requests r
             JOIN role_links l USING(token) ORDER BY r.id LIMIT ? OFFSET ?""",
            (PAGE + 1, PAGE * page),
        ).fetchall()

    def lookup(self, number: int):
        row = self.db.execute(
            """SELECT r.person,l.issuer,l.role FROM role_requests r
             JOIN role_links l USING(token) WHERE r.id=?""",
            (number,),
        ).fetchone()
        if not row:
            raise Unavailable
        return row[0], row[1], Role(row[2])

    def decline(self, number: int):
        self.db.execute("DELETE FROM role_requests WHERE id=?", (number,))
