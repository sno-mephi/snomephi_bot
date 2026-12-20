from sqlite3 import Connection


class Attachments:
    def __init__(self, db: Connection):
        self.db = db

    def find(self, uid):
        row = self.db.execute("SELECT id FROM files WHERE uid=?", (uid,)).fetchone()
        return row[0] if row else None

    def save(self, uid, data):
        self.db.execute("INSERT OR IGNORE INTO files(uid,content) VALUES (?,?)", (uid, data))
        return self.find(uid)

    def discard_unused(self, file):
        self.db.execute(
            """DELETE FROM files WHERE id=? AND NOT EXISTS (SELECT 1 FROM entries WHERE file=?)
                           AND NOT EXISTS (SELECT 1 FROM posts WHERE file=?)""",
            (file, file, file),
        )
