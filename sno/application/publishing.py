from dataclasses import dataclass
from typing import Protocol

from sno.domain import AccessDenied, Link, Post, PublicationStatus, Unavailable


class PublicationStore(Protocol):
    def get(self, number: int) -> Post: ...
    def submit_review(self, number: int, now: int) -> None: ...
    def finish_review(self, number: int, editor: int | None) -> None: ...
    def for_author(self, author: int, page: int) -> list[Post]: ...
    def drafts(self, author: int, page: int) -> list[Post]: ...
    def create(self, author: int, payload: dict, file: int | None) -> int: ...
    def replace(self, number: int, payload: dict, file: int | None) -> None: ...
    def update_content(self, number: int, payload: dict) -> None: ...
    def set_links(self, number: int, links: tuple[Link, ...]) -> None: ...
    def toggle_topic(self, number: int, topic: int) -> None: ...
    def delete(self, number: int) -> None: ...
    def schedule(self, number: int, due: int | None) -> None: ...
    def pending(self, now: int, number: int | None = None) -> list[Post]: ...
    def subscribers(self, number: int) -> list[int]: ...
    def mark_published(self, number: int, now: int) -> None: ...


@dataclass(frozen=True)
class Editorial:
    store: PublicationStore
    author: int

    def publications(self, page: int):
        return self.store.for_author(self.author, page)

    def drafts(self, page: int):
        return self.store.drafts(self.author, page)

    def get(self, number: int) -> Post:
        post = self.store.get(number)
        if post.author != self.author:
            raise AccessDenied
        return post

    def draft(self, number: int) -> Post:
        post = self.get(number)
        post.require_draft()
        if post.review_id is not None:
            raise Unavailable
        return post

    def submit(self, number: int, now: int):
        self.draft(number).confirmable()
        self.store.submit_review(number, now)

    def withdraw(self, number: int, revision: int):
        post = self.get(number)
        post.require_review(revision)
        post.require_draft()
        self.store.finish_review(number, None)

    def review(self, number: int, revision: int):
        post = self.store.get(number)
        post.require_review(revision)
        if post.author == self.author:
            raise AccessDenied
        post.confirmable()
        return post

    def decide(self, number: int, revision: int, accept: bool):
        post = self.review(number, revision)
        self.store.finish_review(number, self.author if accept else None)
        return post.author

    def create(self, payload: dict, file: int | None) -> int:
        return self.store.create(self.author, payload, file)

    def replace(self, number: int, payload: dict, file: int | None):
        self.draft(number)
        self.store.replace(number, payload, file)

    def update_content(self, number: int, payload: dict):
        """Change text or presentation without changing the saved attachment."""
        self.draft(number)
        self.store.update_content(number, payload)

    def save_link(self, number: int, label: str, url: str, position: int = 0):
        links = self.draft(number).with_link(Link(label, url), position)
        self.store.set_links(number, links)

    def remove_link(self, number: int, position: int):
        links = self.draft(number).links
        if not 1 <= position <= len(links):
            raise Unavailable
        self.store.set_links(number, links[: position - 1] + links[position:])

    def clear_links(self, number: int):
        self.draft(number)
        self.store.set_links(number, ())

    def toggle_topic(self, number: int, topic: int):
        self.draft(number)
        self.store.toggle_topic(number, topic)

    def delete(self, number: int):
        self.draft(number)
        self.store.delete(number)

    def schedule(self, number: int, due: int, now: int):
        self.draft(number).confirmable()
        if due and due <= now:
            raise ValueError("Schedule must be in the future")
        self.store.schedule(number, due or now)

    def unschedule(self, number: int):
        if self.get(number).status != PublicationStatus.SCHEDULED:
            raise Unavailable
        self.store.schedule(number, None)


@dataclass(frozen=True)
class Broadcast:
    post: Post
    recipients: list[int]


def release_due(store: PublicationStore, now: int, number: int | None = None) -> list[Broadcast]:
    """The caller enqueues each broadcast in the same transaction."""
    broadcasts = []
    for post in store.pending(now, number):
        broadcasts.append(Broadcast(post, store.subscribers(post.id)))
        store.mark_published(post.id, now)
    return broadcasts
