"""Choose available shortcuts from the current input mode, conversation and role."""

from sno.application.access import Access, Role

PERMANENT = ("menu", "help")
HOME = PERMANENT + ("ask", "my", "week", "news", "subscriptions", "name")
QUESTION_DRAFT = {"write", "reword", "refile"}
POST_DRAFT = {"editing", "handoff", "text", "media", "replace", "button", "when", "confirm"}


def contextual(state: str, *, access: Access, dialog: bool, now: int) -> tuple[str, ...]:
    can_write = access.allows(Role.AUTHOR)
    mode, _, args = state.partition(":")
    if mode == "live" and dialog and int(args.partition(":")[2]) > now:
        return ("end", "chat")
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
    if mode in ("rolepick", "roles", "revoke", "invite") and access.allows(Role.ADMIN):
        return ("team", "cancel")
    if dialog:
        return ("chat", "end")
    return ()


def menu_for(state: str, *, access: Access, dialog: bool, now: int) -> tuple[str, ...]:
    context = contextual(state, access=access, dialog=dialog, now=now)
    keys = list(context + (PERMANENT if context else HOME))
    if access.allows(Role.ADMIN):
        keys.append("team")
    if access.roles:
        keys.append("admin")
    if not context and access.allows(Role.AUTHOR):
        keys.extend(["post", "drafts"])
    if access.allows(Role.ANALYST):
        keys.append("stats")
    return tuple(dict.fromkeys(keys))
