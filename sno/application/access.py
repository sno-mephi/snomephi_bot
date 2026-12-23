"""Access policies shared by command menus, callbacks and staff management."""

from dataclasses import dataclass
from enum import IntFlag
from typing import Protocol

from sno.domain import AccessDenied, Unavailable


class Role(IntFlag):
    USER = 0
    ADMIN = 1
    EDITOR = 2
    MODERATOR = 4
    ANALYST = 8
    AUTHOR = 16
    OWNER = 32
    AUDITOR = 64


STANDARD = Role.ADMIN | Role.EDITOR | Role.MODERATOR | Role.ANALYST | Role.AUTHOR
ASSIGNABLE = STANDARD | Role.AUDITOR
OWNER_MANAGED = Role.ADMIN | Role.AUDITOR
ROLE_LABELS = {
    Role.ADMIN: "Администратор",
    Role.EDITOR: "Редактор",
    Role.MODERATOR: "Модератор",
    Role.ANALYST: "Аналитик",
    Role.AUTHOR: "Автор",
    Role.AUDITOR: "Аудитор",
}


def describe_roles(roles: Role) -> str:
    return ", ".join(label for role, label in ROLE_LABELS.items() if roles & role) or "Пользователь"


@dataclass(frozen=True)
class Access:
    roles: Role

    def allows(self, permission: Role) -> bool:
        effective = self.roles
        if effective & Role.OWNER:
            effective |= Role.ADMIN | Role.AUDITOR
        if effective & Role.ADMIN:
            effective |= STANDARD
        if effective & Role.AUDITOR:
            effective |= Role.ANALYST
        if effective & Role.EDITOR:
            effective |= Role.AUTHOR | Role.ANALYST
        return effective & permission == permission

    def loses(self, permission: Role, after: Role) -> bool:
        return self.allows(permission) and not Access(after).allows(permission)

    def require(self, permission: Role):
        if not self.allows(permission):
            raise AccessDenied


@dataclass(frozen=True)
class Member:
    person: int
    name: str
    roles: Role
    version: int


@dataclass(frozen=True)
class Request:
    number: int
    member: Member
    issuer: int
    role: Role


class Membership(Protocol):
    owner: int

    def member(self, person: int) -> Member: ...
    def identify(self, person: int, label: str) -> None: ...
    def link(self, issuer: int, role: Role) -> str: ...
    def invitation(self, token: str) -> tuple[int, Role]: ...
    def request(self, person: int, token: str) -> int | None: ...
    def lookup(self, number: int) -> tuple[int, int, Role]: ...
    def decline(self, number: int) -> None: ...
    def update(self, actor: int, before: Member, roles: Role, now: int) -> None: ...


@dataclass(frozen=True)
class Team:
    store: Membership
    actor: int
    now: int

    def editable(self, person: int, roles: Role = Role.USER) -> Member:
        actor = Access(self.store.member(self.actor).roles)
        actor.require(Role.ADMIN)
        if person in (self.actor, self.store.owner) or not 0 < person < 2**52:
            raise AccessDenied
        if int(roles) & ~int(ASSIGNABLE):
            raise AccessDenied
        target = self.store.member(person)
        if (roles | target.roles) & OWNER_MANAGED:
            actor.require(Role.OWNER)
        return target

    def change(self, person: int, version: int, roles: Role) -> Member:
        before = self.editable(person, roles)
        if before.version != version:
            raise Unavailable
        if roles != before.roles:
            self.store.update(self.actor, before, roles, self.now)
        return before

    def require_inviter(self, role: Role):
        if not role or int(role) & ~int(ASSIGNABLE):
            raise AccessDenied
        Access(self.store.member(self.actor).roles).require(
            Role.OWNER if role & OWNER_MANAGED else Role.ADMIN
        )

    def applicant(self, person: int, role: Role) -> Member:
        self.require_inviter(role)
        target = self.editable(person, role)
        if Access(target.roles).allows(role):
            raise Unavailable
        return target

    def invite(self, role: Role) -> str:
        self.require_inviter(role)
        return self.store.link(self.actor, role)

    def join(self, token: str, profile: str) -> Request | None:
        issuer, role = self.store.invitation(token)
        Team(self.store, issuer, self.now).applicant(self.actor, role)
        self.store.identify(self.actor, profile)
        number = self.store.request(self.actor, token)
        if number is None:
            return None
        return Request(number, self.store.member(self.actor), issuer, role)

    def pending(self, number: int) -> Request:
        Access(self.store.member(self.actor).roles).require(Role.OWNER)
        person, issuer, role = self.store.lookup(number)
        return Request(number, self.store.member(person), issuer, role)

    def decide(self, number: int, approve: bool) -> Request:
        request = self.pending(number)
        if approve:
            member = Team(self.store, request.issuer, self.now).applicant(request.member.person, request.role)
            self.change(member.person, member.version, member.roles | request.role)
        else:
            self.store.decline(number)
        return request
