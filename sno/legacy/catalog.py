"""Names and serialization used by old_snomephi_bot."""

import datetime as dt

from sno.presentation import MOSCOW

TAGS = {
    "maths": "Математика",
    "engineering": "Инженерия",
    "science": "Естественные науки",
    "it": "IT",
    "clubs": "Кружки и клубы",
    "conference": "Конференции",
    "olympiad": "Олимпиады",
    "education": "Образовательные мероприятия",
    "popsci": "Научно-популярные мероприятия",
    "tours": "Экскурсии",
    "scientific_seminars": "Научные семинары",
}
TOPIC_NAMES = {**TAGS, "clubs": "Кружки и проекты", "magistracy": "Магистратура"}
WEEK = "Мероприятия недели"
SETTINGS = "Настройка рассылки"
EDITOR = "Рассылка уведомлений"
TIMER = "Рассылка по таймеру"


def timestamp(value: str) -> int:
    return int(dt.datetime.strptime(value, "%d.%m.%Y %H:%M").replace(tzinfo=MOSCOW).timestamp())


def payload(post: dict) -> dict:
    text = post.get("text") or ""
    if not isinstance(text, str) or not (text or post.get("photo")):
        raise ValueError("Empty legacy post")
    if post.get("photo"):
        return {"photo": post["photo"], "caption": text, "parse_mode": "HTML"}
    return {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}


def buttons(post: dict) -> list[tuple[str, str]]:
    return [
        (b.get("name") or b.get("title"), b.get("url") or b.get("link"))
        for b in (post.get("keyboard") or post.get("buttons") or [])
    ]


def draft(user: dict) -> dict | None:
    status = user.get("status") or []
    if not status:
        return None
    if status[0].startswith("alert_creator") and len(status) >= 6:
        return {
            "photo_uid": user.get("alert_uid"),
            "text": status[2],
            "keyboard": status[3],
            "photo": status[4],
            "tags": status[5],
        }
    if "salert" in status[0]:
        return user.get("salert")
    return None
