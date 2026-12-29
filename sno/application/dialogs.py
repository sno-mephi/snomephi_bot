"""A private conversation is opt-in. Access starts with a tap inside the team chat."""

from dataclasses import dataclass
from typing import Protocol

from sno.application.tickets import MAX_PARTS, TicketStore
from sno.domain import AlreadyAssigned, Dialog, Entry, Status, Ticket, Unavailable


class DialogStore(Protocol):
    def invite(self, member: int, ticket: int, expires: int) -> None: ...
    def invited(self, member: int, now: int) -> int | None: ...
    def page(self, person: int, offset: int, limit: int) -> list[Dialog]: ...
    def allow_undo(self, ticket: int, actor: int, token: int, now: int, expires: int) -> None: ...
    def recent_close(self, actor: int, now: int) -> tuple[int, int] | None: ...
    def consume_undo(self, ticket: int, actor: int, token: int, now: int) -> bool: ...
    def for_ticket(self, ticket: int) -> Dialog | None: ...
    def start(self, dialog: Dialog) -> None: ...
    def finish(self, ticket: int) -> None: ...
    def record(self, dialog: Dialog, author: int, payload: dict, file: int | None, now: int) -> None: ...
    def held(self, ticket: int, author: int) -> list[Entry]: ...
    def clear(self, ticket: int, author: int) -> None: ...
    def release(self, dialog: Dialog, author: int, now: int) -> None: ...


class OwnQuestion(Exception):
    pass


UNDO_SECONDS = 30
PAGE_SIZE = 8


@dataclass(frozen=True)
class Conversations:
    store: DialogStore
    tickets: TicketStore
    user: int
    now: int

    def page(self, page: int = 0) -> list[Dialog]:
        return self.store.page(self.user, page * PAGE_SIZE, PAGE_SIZE + 1)

    def for_ticket(self, number: int) -> Dialog | None:
        return self.store.for_ticket(number)

    def require(self, number: int) -> Dialog:
        dialog = self.for_ticket(number)
        if not dialog:
            raise Unavailable
        dialog.peer(self.user)
        return dialog

    def check_available(self, number: int) -> Ticket:
        case = self.tickets.get(number)
        case.require_active()
        if case.person == self.user:
            raise OwnQuestion
        if case.assigned and case.assigned != self.user:
            raise AlreadyAssigned
        return case

    def invite(self, number: int):
        self.check_available(number)
        self.store.invite(self.user, number, self.now + 600)

    def preview(self, number: int) -> Ticket:
        if self.store.invited(self.user, self.now) != number:
            raise Unavailable
        return self.check_available(number)

    def begin(self, number: int, version: int) -> Dialog:
        case = self.preview(number)
        if self.for_ticket(number):
            raise AlreadyAssigned
        dialog = Dialog(number, case.person, self.user, version)
        self.store.start(dialog)
        self.tickets.change_status(number, Status.WORKING, self.now, self.user)
        return dialog

    def relay(self, number: int, payload: dict, file: int | None) -> int:
        dialog = self.require(number)
        self.store.record(dialog, self.user, payload, file, self.now)
        return dialog.peer(self.user)

    def hold(self, number: int, payload: dict, file: int | None) -> tuple[list[Entry], bool]:
        self.require(number)
        items = self.store.held(number, self.user)
        if len(items) >= MAX_PARTS:
            return items, True
        self.tickets.add(number, self.user, "held", payload, file, self.now)
        return self.store.held(number, self.user), False

    def release(self, number: int, last: int) -> tuple[Dialog, list[Entry]]:
        dialog = self.require(number)
        items = self.store.held(number, self.user)
        if not items or items[-1].id != last:
            raise Unavailable
        self.store.release(dialog, self.user, self.now)
        return dialog, items

    def finish(self, number: int, version: int, token: int) -> Dialog:
        dialog = self.require(number)
        if dialog.version != version:
            raise Unavailable
        self.store.finish(number)
        self.store.allow_undo(number, self.user, token, self.now, self.now + UNDO_SECONDS)
        self.tickets.change_status(number, Status.CLOSED, self.now, dialog.responder)
        return dialog

    def undo(self, number: int, token: int, version: int) -> Dialog:
        case = self.tickets.get(number)
        if case.status != Status.CLOSED or not case.assigned or self.for_ticket(number):
            raise Unavailable
        dialog = Dialog(number, case.person, case.assigned, version)
        dialog.peer(self.user)
        if not self.store.consume_undo(number, self.user, token, self.now):
            raise Unavailable
        self.store.start(dialog)
        self.tickets.change_status(number, Status.WORKING, self.now, dialog.responder)
        return dialog
