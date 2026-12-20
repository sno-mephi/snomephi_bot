"""Small Telegram-native headings, quotes and file labels."""

from aiogram.utils.formatting import Bold, Text


def formatted(*parts) -> dict:
    text, entities = Text(*parts).render()
    return {
        "text": text,
        "entities": [e.model_dump(exclude_none=True) for e in entities],
        "link_preview_options": {"is_disabled": True},
    }


def labeled(payload: dict, heading: str) -> dict | None:
    """Prepend a bot label without changing offsets inside the original content."""
    if "text" not in payload and "caption" not in payload:
        return None
    key = "text" if "text" in payload else "caption"
    entities = "entities" if key == "text" else "caption_entities"
    original = payload.get(key, "")
    prefix = heading + ("\n\n" if original else "")
    if len(prefix + original) > (4096 if key == "text" else 1024):
        return None
    shift = len(prefix.encode("utf-16-le")) // 2
    adjusted = [{**entity, "offset": entity["offset"] + shift} for entity in payload.get(entities, [])]
    return {**payload, key: prefix + original, entities: formatted(Bold(heading))["entities"] + adjusted}
