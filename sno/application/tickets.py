from dataclasses import dataclass
from typing import Protocol

from sno.application.history import HistoryStore
from sno.domain import Entry, Status, Ticket, Unavailable

MAX_PARTS = 10


class TicketStore(HistoryStore, Protocol):
    def create(self, person: int, topic: str, signature: str, now: int) -> int: ...
    def sign(self, number: int, signature: str) -> None: ...
    def for_student(self, student: int, page: int) -> list[Ticket]: ...
    def inbox(self, page: int) -> list[Ticket]: ...
    def drafts(self, number: int) -> list[Entry]: ...
    def add(self, number: int, author: int, side: str, payload: dict, file: int | None, now: int) -> int: ...
    def discard(self, number: int) -> None: ...
    def change_part(self, entry_id: int, payload: dict, file: int | None) -> None: ...
    def remove_part(self, entry_id: int) -> None: ...
    def submit(self, number: int, now: int) -> None: ...
    def pending_reply(self, entry_id: int, author: int) -> Entry: ...
    def drop_reply(self, entry_id: int) -> None: ...
    def confirm_reply(self, entry_id: int, now: int) -> None: ...
    def change_status(self, number: int, status: Status, now: int, assigned: int | None) -> None: ...


@dataclass(frozen=True)
class Draft:
    ticket: Ticket
    entries: list[Entry]
    overflow: bool

    def part(self, entry_id: int) -> Entry:
        for item in self.entries:
            if item.id == entry_id:
                return item
        raise Unavailable


@dataclass(frozen=True)
class StudentTickets:
    store: TicketStore
    student: int
    now: int

    def begin(self, topic: str, signature: str) -> int:
        return self.store.create(self.student, topic, signature, self.now)

    def sign(self, number: int, signature: str):
        if self.owned(number).status != Status.DRAFT:
            raise Unavailable
        self.store.sign(number, signature)

    def owned(self, number: int) -> Ticket:
        ticket = self.store.get(number)
        ticket.require_owner(self.student)
        return ticket

    def draft(self, number: int, payload: dict | None = None, file: int | None = None) -> Draft:
        ticket = self.owned(number)
        if ticket.status == Status.CLOSED:
            raise Unavailable
        entries = self.store.drafts(number)
        overflow = payload is not None and len(entries) >= MAX_PARTS
        if payload and not overflow:
            self.store.add(number, self.student, "student", payload, file, self.now)
            entries = self.store.drafts(number)
        return Draft(ticket, entries, overflow)

    def change_part(self, number: int, entry_id: int, payload: dict, file: int | None):
        self.draft(number).part(entry_id)
        self.store.change_part(entry_id, payload, file)

    def remove_part(self, number: int, entry_id: int):
        draft = self.draft(number)
        draft.part(entry_id)
        if len(draft.entries) < 2:
            raise Unavailable
        self.store.remove_part(entry_id)

    def submit(self, number: int, expected_count: int | None) -> tuple[Ticket, list[Entry]]:
        ticket = self.owned(number)
        drafts = self.store.drafts(number)
        if not drafts or ticket.status == Status.CLOSED:
            raise Unavailable
        if expected_count is not None and len(drafts) != expected_count:
            raise Unavailable
        self.store.submit(number, self.now)
        return self.store.get(number), drafts

    def discard(self, number: int):
        self.owned(number)
        self.store.discard(number)

    def mine(self, page: int):
        return self.store.for_student(self.student, page)


@dataclass(frozen=True)
class TeamTickets:
    store: TicketStore
    member: int
    now: int

    def draft_reply(self, number: int, payload: dict, file: int | None) -> int:
        self.store.get(number).require_active()
        return self.store.add(number, self.member, "team", payload, file, self.now)

    def cancel_reply(self, entry_id: int):
        self.store.pending_reply(entry_id, self.member)
        self.store.drop_reply(entry_id)

    def reply(self, entry_id: int) -> tuple[Ticket, Entry]:
        entry = self.store.pending_reply(entry_id, self.member)
        ticket = self.store.get(entry.ticket)
        ticket.require_active()
        self.store.confirm_reply(entry_id, self.now)
        self.store.change_status(ticket.id, Status.ANSWERED, self.now, ticket.assigned)
        return ticket, entry

    def take(self, number: int) -> Ticket:
        ticket = self.store.get(number)
        ticket.claim(self.member)
        self.store.change_status(number, Status.WORKING, self.now, self.member)
        return ticket

    def close(self, number: int) -> Ticket:
        ticket = self.store.get(number)
        ticket.require_active()
        self.store.change_status(number, Status.CLOSED, self.now, ticket.assigned)
        return ticket

    def recent(self, number: int, limit: int):
        return self.store.page(number, max(0, self.store.count(number) - limit), limit)

    def inbox(self, page: int):
        return self.store.inbox(page)
