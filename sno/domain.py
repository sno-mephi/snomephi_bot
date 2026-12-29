"""Rules shared by the student, team and editorial workflows."""

from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit


class Unavailable(Exception):
    """Missing, inaccessible, or no longer in the expected state."""


class AccessDenied(Exception):
    """The actor lacks permission. Never include protected content in the response."""


class AlreadyAssigned(Exception):
    """Another team member is working on this ticket."""


class Status(StrEnum):
    DRAFT = "draft"
    OPEN = "open"
    WORKING = "working"
    ANSWERED = "answered"
    CLOSED = "closed"


@dataclass(frozen=True)
class Ticket:
    id: int
    person: int
    topic: str
    alias: str
    status: Status
    updated: int
    assigned: int | None

    def require_owner(self, person: int):
        if self.person != person:
            raise AccessDenied

    def require_active(self):
        if self.status in (Status.DRAFT, Status.CLOSED):
            raise Unavailable

    def claim(self, member: int):
        self.require_active()
        if self.assigned and self.assigned != member:
            raise AlreadyAssigned
        if self.status != Status.OPEN:
            raise Unavailable


@dataclass(frozen=True)
class Entry:
    id: int
    ticket: int
    author: int
    side: str
    payload: dict
    size: int | None = None
    created: int = 0


@dataclass(frozen=True)
class Dialog:
    ticket: int
    student: int
    responder: int
    version: int = 0

    def peer(self, user: int) -> int:
        if user == self.student:
            return self.responder
        if user == self.responder:
            return self.student
        raise Unavailable


class PublicationStatus(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    SENT = "sent"


@dataclass(frozen=True)
class Link:
    label: str
    url: str

    def __post_init__(self):
        if not 1 <= len(self.label) <= 42 or "\n" in self.label:
            raise ValueError("Invalid button label")
        if not self.url.startswith("https://") or len(self.url) > 1024 or any(c.isspace() for c in self.url):
            raise ValueError("Expected HTTPS URL")
        parts = urlsplit(self.url)
        if not parts.hostname or parts.port == 0 or parts.username:
            raise ValueError("Invalid URL")


TOPIC_LIMIT = 40


@dataclass(frozen=True)
class Topic:
    id: int
    title: str


@dataclass(frozen=True)
class Post:
    id: int
    author: int
    payload: dict
    links: tuple[Link, ...]
    topics: tuple[Topic, ...]
    status: PublicationStatus
    due: int | None
    published: int | None
    review_id: int | None = None

    def require_review(self, revision: int):
        if self.review_id != revision:
            raise Unavailable

    def require_draft(self):
        if self.status != PublicationStatus.DRAFT:
            raise Unavailable

    def confirmable(self):
        self.require_draft()
        if not self.topics:
            raise Unavailable

    def with_link(self, link: Link, position: int = 0) -> tuple[Link, ...]:
        self.require_draft()
        if not 0 <= position <= len(self.links):
            raise Unavailable
        if position:
            return (*self.links[: position - 1], link, *self.links[position:])
        if len(self.links) >= 4:
            raise ValueError("Post already has four links")
        return (*self.links, link)
