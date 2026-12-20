"""Notify administrators only on a change of state, including across restarts."""

import logging
from sqlite3 import Connection

from sno.sqlite.database import set_value, setting, transaction
from sno.sqlite.outbox import Outbox
from sno.storage import Storage
from sno.telegram.context import queue

logger = logging.getLogger(__name__)


def check_storage(db: Connection, admins: set[int], storage: Storage):
    previous = setting(db, "disk_low") == "1"
    low = storage.low(previous)
    if low == previous:
        return
    if low:
        logger.warning("Low disk space: %s bytes free", storage.free)
        title = "⚠️ На диске бота СНО мало места. Освободите место для новых сообщений и резервной копии."
    else:
        logger.info("Disk space restored")
        title = "✅ На диске бота СНО снова достаточно места."
    with transaction(db):
        for admin in admins:
            queue(Outbox(db), admin, f"{title}\n{storage.description}")
        set_value(db, "disk_low", int(low))
