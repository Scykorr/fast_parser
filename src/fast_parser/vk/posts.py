"""Turn a VK wall post into an article item."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fast_parser.rss.parser import ParsedItem
from fast_parser.telegram.posts import acceptable  # same ads / length rules

_MIN_CHARS = 40


def wall_url(*, owner_id: int, post_id: int) -> str:
    return f"https://vk.com/wall{owner_id}_{post_id}"


def to_item(
    *,
    owner_id: int,
    post_id: int,
    text: str,
    published_at: datetime | None,
    screen_name: str | None = None,
    likes: int | None = None,
    views: int | None = None,
    links: list[str] | None = None,
) -> ParsedItem:
    url = wall_url(owner_id=owner_id, post_id=post_id)
    title = _title(text)
    extra = {
        "vk_owner_id": owner_id,
        "vk_post_id": post_id,
        "vk_screen_name": screen_name,
        "likes": likes,
        "views": views,
        "links": links or [],
    }
    return ParsedItem(
        guid=f"vk:{owner_id}:{post_id}",
        url=url,
        title=title,
        summary=title,
        text=text.strip(),
        authors=[],
        published_at=published_at,
        categories=[],
        origin="vk",
        language="ru",
        extra=extra,
    )


def parse_unix(ts: int | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def _title(text: str) -> str:
    line = text.strip().splitlines()[0].strip() if text.strip() else ""
    line = re.sub(r"<[^>]+>", "", line)
    line = re.sub(r"\s+", " ", line)
    if not line:
        return "Пост VK"
    if len(line) > 180:
        return line[:177].rstrip() + "…"
    return line


__all__ = ["acceptable", "to_item", "wall_url", "parse_unix", "_MIN_CHARS"]
