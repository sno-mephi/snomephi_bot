"""Disk budget for the SQLite snapshot and its compressed copy on the same volume."""

import shutil
from dataclasses import dataclass
from sqlite3 import Connection

GIB = 1024**3


@dataclass(frozen=True)
class Storage:
    free: int
    database: int

    @property
    def threshold(self) -> int:
        return 2 * self.database + GIB

    def low(self, previously_low: bool) -> bool:
        # A small buffer prevents repeated alerts near the threshold.
        return self.free < self.threshold + (GIB // 4 if previously_low else 0)

    @property
    def description(self) -> str:
        return f"Свободно {self.free / GIB:.2f} ГиБ · порог {self.threshold / GIB:.2f} ГиБ"


def measure(db: Connection) -> Storage:
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    return Storage(shutil.disk_usage(path).free, pages * page_size)
