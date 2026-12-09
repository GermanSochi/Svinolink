from __future__ import annotations

from aiogram.types import Message

from instagram_urls import clean_instagram_url, extract_instagram_url, is_instagram_media_url


def url_from_message(message: Message) -> str | None:
    text = message.text or message.caption or ""
    found = extract_instagram_url(text)
    if found:
        return found

    for entity in message.entities or message.caption_entities or []:
        if entity.type == "text_link":
            candidate = entity.url or ""
        elif entity.type == "url":
            candidate = entity.extract_from(text)
        else:
            continue
        if is_instagram_media_url(candidate):
            return clean_instagram_url(candidate)
    return None
