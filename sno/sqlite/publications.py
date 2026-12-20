import json
from sqlite3 import Connection, Row

from sno.domain import Link, Post, PublicationStatus, Topic, Unavailable
from sno.sqlite.database import encode

SELECT_POST = """
    SELECT p.*, r.id AS review_id, (
        SELECT json_group_array(json_array(id,title))
        FROM (SELECT t.id,t.title FROM post_topics pt JOIN topics t ON t.id=pt.topic
              WHERE pt.post=p.id ORDER BY t.id)
    ) AS topics FROM posts p LEFT JOIN post_reviews r ON r.post=p.id"""


def post(row: Row | None) -> Post:
    if row is None:
        raise Unavailable
    return Post(
        row["id"],
        row["author"],
        json.loads(row["payload"]),
        tuple(Link(*button[0]) for button in json.loads(row["buttons"])),
        tuple(Topic(*item) for item in json.loads(row["topics"])),
        PublicationStatus(row["status"]),
        row["due"],
        row["published"],
        row["review_id"],
    )


class Publications:
    def __init__(self, db: Connection):
        self.db = db

    def get(self, number):
        return post(self.db.execute(SELECT_POST + " WHERE p.id=?", (number,)).fetchone())

    def review_count(self, editor):
        return self.db.execute(
            "SELECT count(*) FROM post_reviews r JOIN posts p ON p.id=r.post WHERE p.author<>?", (editor,)
        ).fetchone()[0]

    def submit_review(self, number, now):
        self.db.execute("INSERT INTO post_reviews(post,submitted) VALUES (?,?)", (number, now))

    def reviews(self, editor, page):
        rows = self.db.execute(
            SELECT_POST
            + " WHERE r.id IS NOT NULL AND p.author<>? ORDER BY r.submitted,p.id LIMIT 9 OFFSET ?",
            (editor, page * 8),
        )
        return [post(row) for row in rows]

    def finish_review(self, number, editor):
        if not self.db.execute("DELETE FROM post_reviews WHERE post=?", (number,)).rowcount:
            raise Unavailable
        if editor:
            self.db.execute("UPDATE posts SET author=? WHERE id=?", (editor, number))

    def for_author(self, author, page):
        rows = self.db.execute(
            SELECT_POST
            + """
            WHERE p.author=?
            ORDER BY CASE
                WHEN p.status='sent' THEN 3
                WHEN p.status='scheduled' THEN 2
                WHEN r.id IS NOT NULL THEN 1
                ELSE 0 END,
                CASE WHEN p.status='scheduled' THEN p.due END,
                p.published DESC, p.id DESC
            LIMIT 9 OFFSET ?""",
            (author, page * 8),
        )
        return [post(row) for row in rows]

    def drafts(self, author, page):
        rows = self.db.execute(
            SELECT_POST
            + " WHERE p.author=? AND p.status='draft' AND r.id IS NULL ORDER BY p.id DESC LIMIT 9 OFFSET ?",
            (author, page * 8),
        )
        return [post(row) for row in rows]

    def scheduled_count(self, author):
        return self.db.execute(
            "SELECT count(*) FROM posts WHERE author=? AND status='scheduled'", (author,)
        ).fetchone()[0]

    def scheduled(self, author, page):
        rows = self.db.execute(
            SELECT_POST + " WHERE p.author=? AND p.status='scheduled' ORDER BY p.due,p.id LIMIT 9 OFFSET ?",
            (author, page * 8),
        )
        return [post(row) for row in rows]

    def feed(self):
        rows = self.db.execute(
            SELECT_POST + " WHERE p.status='sent' ORDER BY p.published DESC,p.id DESC LIMIT 10"
        )
        return [post(row) for row in rows]

    def weekly(self, since):
        row = self.db.execute(
            SELECT_POST
            + """ WHERE EXISTS (SELECT 1 FROM post_topics WHERE post=p.id AND topic=1)
                    AND p.status='sent' AND p.published>=?
                              ORDER BY p.published DESC,p.id DESC LIMIT 1""",
            (since,),
        ).fetchone()
        return post(row) if row else None

    def create(self, author, payload, file):
        return self.db.execute(
            "INSERT INTO posts(author,payload,file) VALUES (?,?,?)", (author, encode(payload), file)
        ).lastrowid

    def replace(self, number, payload, file):
        self.db.execute("UPDATE posts SET payload=?,file=? WHERE id=?", (encode(payload), file, number))

    def update_content(self, number, payload):
        self.db.execute("UPDATE posts SET payload=? WHERE id=?", (encode(payload), number))

    def set_links(self, number, links):
        self.db.execute(
            "UPDATE posts SET buttons=? WHERE id=?",
            (encode([[[link.label, link.url]] for link in links]), number),
        )

    def toggle_topic(self, number, topic):
        removed = self.db.execute("DELETE FROM post_topics WHERE post=? AND topic=?", (number, topic))
        if removed.rowcount:
            return
        cursor = self.db.execute(
            "INSERT INTO post_topics(post,topic) SELECT ?,id FROM topics WHERE id=?",
            (number, topic),
        )
        if not cursor.rowcount:
            raise Unavailable

    def delete(self, number):
        self.db.execute("DELETE FROM posts WHERE id=?", (number,))

    def schedule(self, number, due):
        status = "draft" if due is None else "scheduled"
        self.db.execute("UPDATE posts SET status=?,due=? WHERE id=?", (status, due, number))

    def due_numbers(self, now):
        return [
            r[0]
            for r in self.db.execute(
                "SELECT id FROM posts WHERE status='scheduled' AND due<=? ORDER BY due,id", (now,)
            )
        ]

    def pending(self, now, number=None):
        rows = self.db.execute(
            SELECT_POST
            + """ WHERE p.status='scheduled' AND p.due<=?
                AND (? IS NULL OR p.id=?) ORDER BY p.due,p.id""",
            (now, number, number),
        )
        return [post(row) for row in rows]

    def audience_size(self, number):
        return self.db.execute("SELECT count(*) FROM post_recipients WHERE post=?", (number,)).fetchone()[0]

    def subscribers(self, number):
        rows = self.db.execute("SELECT person FROM post_recipients WHERE post=?", (number,))
        return [row[0] for row in rows]

    def mark_published(self, number, now):
        self.db.execute("UPDATE posts SET status='sent',published=? WHERE id=?", (now, number))
