"""Choose available shortcuts from the current input mode, conversation and role."""

from sno.application.access import Access, Role

HOME = ("ask", "my", "week", "news", "subscriptions", "name")
QUESTION_DRAFT = {"write", "reword", "refile"}
POST_DRAFT = {"editing", "handoff", "text", "media", "replace", "button", "when", "confirm"}


def menu_for(state: str, *, access: Access, dialog: bool, now: int) -> tuple[str, ...]:
    can_write = access.allows(Role.AUTHOR)
    mode, _, args = state.partition(":")
    if mode == "live" and dialog and int(args.partition(":")[2]) > now:
        return ("pause", "end", "menu")
    if mode == "held" and dialog:
        return ("cancel",)
    if mode in QUESTION_DRAFT or (mode == "alias" and args not in ("", "0")):
        return ("preview", "cancel")
    if mode in ("ask", "name", "alias", "addtopic", "append"):
        return ("cancel",)
    if mode in ("reportdate", "reportpick") and access.allows(Role.ANALYST):
        return ("cancel",)
    if can_write and mode in POST_DRAFT:
        return ("preview", "drafts", "cancel")
    if can_write and mode == "newpost":
        return ("drafts", "cancel")
    if dialog:
        return ("chat", "end", "menu")
    if mode in ("rolepick", "roles", "revoke", "invite") and access.allows(Role.ADMIN):
        return ("team", "cancel")
    keys = list(HOME)
    if access.allows(Role.ADMIN):
        keys.append("team")
    if access.roles:
        keys.append("admin")
    if can_write:
        keys.extend(["post", "drafts"])
    if access.allows(Role.ANALYST):
        keys.append("stats")
    return tuple(keys)
