"""Access to published correspondence, independent of Telegram navigation."""

from dataclasses import dataclass
from typing import Protocol

from sno.domain import Entry, Ticket, Unavailable

PAGE_SIZE = 10


class HistoryStore(Protocol):
    def get(self, number: int) -> Ticket: ...
    def count(self, number: int) -> int: ...
    def page(self, number: int, offset: int, limit: int) -> list[Entry]: ...
    def published(self, number: int, entry_id: int) -> Entry: ...
    def position(self, number: int, entry_id: int) -> int: ...


@dataclass(frozen=True)
class Page:
    number: int
    total: int
    entries: list[Entry]


@dataclass(frozen=True)
class History:
    store: HistoryStore
    ticket: Ticket

    @classmethod
    def open(cls, store: HistoryStore, number: int, *, reader: int, moderator: bool = False):
        ticket = store.get(number)
        if not moderator:
            ticket.require_owner(reader)
        if ticket.status == "draft":
            raise Unavailable
        return cls(store, ticket)

    def page(self, number: int = 0, *, before: int = 0) -> Page:
        count = self.store.count(self.ticket.id)
        total = (count + PAGE_SIZE - 1) // PAGE_SIZE
        if before:  # Older keyboards used the first entry ID as an exclusive cursor.
            number = max(1, (self.store.position(self.ticket.id, before) + PAGE_SIZE - 2) // PAGE_SIZE)
        number = number or total
        if not 1 <= number <= total:
            raise Unavailable
        return Page(number, total, self.store.page(self.ticket.id, (number - 1) * PAGE_SIZE, PAGE_SIZE))

    def detail(self, entry_id: int) -> tuple[Entry, int]:
        entry = self.store.published(self.ticket.id, entry_id)
        return entry, 1 + (self.store.position(self.ticket.id, entry.id) - 1) // PAGE_SIZE
