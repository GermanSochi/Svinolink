from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_URL_IN_TEXT = re.compile(
    r"https?://[^\s<>]+|(?<![\w./@-])(?:(?:www|m)\.)?instagram\.com\b(?:/[^\s<>]*)?",
    re.IGNORECASE,
)
_POST = re.compile(r"/(?:(?!share/)[\w.]+/)?(reel|reels|tv|p)/([A-Za-z0-9_-]+)/?")
_OTHER_MEDIA = re.compile(r"/(?:stories/[\w.]+/\d+|s/[\w%+=-]+|share/(?:(?:p|reels?)/)?[\w-]+)/?")


def clean_instagram_url(url: str) -> str:
    raw = url.strip().strip("()[]<>.,!?:;\"'")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme not in {"https", "http"} or parts.netloc.lower() not in _INSTAGRAM_HOSTS:
        return ""
    path = parts.path.rstrip("/")
    query = parts.query if path.startswith("/s/") else ""
    return urlunsplit(("https", "www.instagram.com", path, query, ""))


def is_instagram_media_url(url: str) -> bool:
    path = urlsplit(clean_instagram_url(url)).path
    return bool(_POST.fullmatch(path) or _OTHER_MEDIA.fullmatch(path))


def instagram_media_key(url: str) -> str:
    clean = clean_instagram_url(url)
    post = _POST.fullmatch(urlsplit(clean).path)
    return post.group(2) if post else clean


def instagram_preview_url(url: str) -> str | None:
    post = _POST.fullmatch(urlsplit(clean_instagram_url(url)).path)
    if not post:
        return None
    kind, shortcode = post.groups()
    if kind == "reels":
        kind = "reel"
    return f"https://kkinstagram.com/{kind}/{shortcode}"


def extract_instagram_url(text: str) -> str | None:
    for match in _URL_IN_TEXT.finditer(text or ""):
        url = clean_instagram_url(match.group())
        if is_instagram_media_url(url):
            return url
    return None
