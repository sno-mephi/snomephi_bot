"""A private conversation is opt-in. Access starts with a tap inside the team chat."""

from dataclasses import dataclass
from typing import Protocol

from sno.application.tickets import MAX_PARTS, TicketStore
from sno.domain import AlreadyAssigned, Dialog, Entry, Status, Ticket, Unavailable


class DialogStore(Protocol):
    def invite(self, member: int, ticket: int, expires: int) -> None: ...
    def invited(self, member: int, now: int) -> int | None: ...
    def active(self, person: int) -> Dialog | None: ...
    def for_ticket(self, ticket: int) -> Dialog | None: ...
    def start(self, dialog: Dialog) -> None: ...
    def finish(self, ticket: int) -> None: ...
    def record(self, dialog: Dialog, author: int, payload: dict, file: int | None, now: int) -> None: ...
    def held(self, ticket: int, author: int) -> list[Entry]: ...
    def clear(self, ticket: int, author: int) -> None: ...
    def release(self, dialog: Dialog, author: int, now: int) -> None: ...


class OwnQuestion(Exception):
    pass


class Busy(Exception):
    pass


@dataclass(frozen=True)
class Conversations:
    store: DialogStore
    tickets: TicketStore
    user: int
    now: int

    def active(self) -> Dialog | None:
        return self.store.active(self.user)

    def for_ticket(self, number: int) -> Dialog | None:
        return self.store.for_ticket(number)

    def require(self, number: int) -> Dialog:
        dialog = self.active()
        if not dialog or dialog.ticket != number:
            raise Unavailable
        return dialog

    def check_available(self, number: int) -> Ticket:
        case = self.tickets.get(number)
        case.require_active()
        if case.person == self.user:
            raise OwnQuestion
        if case.assigned and case.assigned != self.user:
            raise AlreadyAssigned
        for person in (case.person, self.user):
            dialog = self.store.active(person)
            if dialog and dialog.ticket != number:
                raise Busy
        return case

    def invite(self, number: int):
        self.check_available(number)
        self.store.invite(self.user, number, self.now + 600)

    def preview(self, number: int) -> Ticket:
        if self.store.invited(self.user, self.now) != number:
            raise Unavailable
        return self.check_available(number)

    def begin(self, number: int) -> Dialog:
        case = self.preview(number)
        if self.for_ticket(number):
            raise AlreadyAssigned
        dialog = Dialog(number, case.person, self.user)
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

    def finish(self, number: int) -> Dialog:
        dialog = self.require(number)
        self.store.finish(number)
        self.tickets.change_status(number, Status.CLOSED, self.now, dialog.responder)
        return dialog
