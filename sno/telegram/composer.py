"""Transform Bot API message bodies without breaking formatting or losing media."""

from dataclasses import dataclass

from sno.domain import Unavailable


@dataclass(frozen=True)
class Composition:
    body: dict

    @property
    def text(self) -> str:
        return self.body.get("text", self.body.get("caption", ""))

    @property
    def entities(self) -> list:
        return self.body.get("entities", self.body.get("caption_entities", []))

    @property
    def media(self) -> bool:
        return "text" not in self.body

    @property
    def captionable(self) -> bool:
        return "caption" in self.body

    @property
    def movable_caption(self) -> bool:
        return any(key in self.body for key in ("photo", "video", "animation"))

    def change_text(self, message: dict) -> dict:
        if "text" not in message:
            raise ValueError("Отправьте текст отдельным сообщением.")
        if self.media:
            if not self.captionable:
                raise ValueError("К этому сообщению нельзя добавить подпись. Пришлите текст отдельно.")
            if len(message["text"]) > 1024:
                raise ValueError("В подписи к файлу помещается до 1024 символов. Сократите текст.")
            return {**self.body, "caption": message["text"], "caption_entities": message.get("entities", [])}
        return {**self.body, **message}

    def change_media(self, message: dict) -> dict:
        replacement = Composition(message)
        if "uid" not in message:
            raise ValueError("Пришлите файл, фото, аудио или видео.")
        if not self.text:
            return message
        result = replacement.change_text(self.as_text())
        if replacement.movable_caption and self.body.get("show_caption_above_media"):
            result["show_caption_above_media"] = True
        return result

    def as_text(self) -> dict:
        if not self.text:
            raise ValueError("Сначала добавьте текст поста.")
        return {"text": self.text, "entities": self.entities}

    def toggle_layout(self) -> dict:
        if self.movable_caption:
            return {**self.body, "show_caption_above_media": not self.body.get("show_caption_above_media")}
        if self.media:
            raise Unavailable
        disabled = self.body.get("link_preview_options", {}).get("is_disabled", False)
        return {**self.body, "link_preview_options": {"is_disabled": not disabled}}

    def layout_label(self) -> str:
        if self.movable_caption:
            return "Подпись снизу" if self.body.get("show_caption_above_media") else "Подпись сверху"
        if self.body.get("link_preview_options", {}).get("is_disabled"):
            return "Включить превью ссылок"
        return "Скрыть превью ссылок"
