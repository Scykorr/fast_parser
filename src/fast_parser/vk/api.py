"""Official VK API: wall.get with a service token."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from fast_parser.vk.posts import parse_unix

API = "https://api.vk.com/method"
API_VERSION = "5.199"


@dataclass
class VkPost:
    owner_id: int
    post_id: int
    text: str
    published_at: Any
    likes: int | None = None
    views: int | None = None
    links: list[str] | None = None
    is_pinned: bool = False


def wall_get(
    *,
    token: str,
    owner_id: int | None = None,
    domain: str | None = None,
    count: int = 50,
    offset: int = 0,
    client: httpx.Client | None = None,
) -> list[VkPost]:
    if owner_id is None and not domain:
        raise ValueError("нужен owner_id или domain")
    params: dict[str, Any] = {
        "access_token": token,
        "v": API_VERSION,
        "count": min(max(count, 1), 100),
        "offset": max(offset, 0),
        "filter": "owner",
    }
    if owner_id is not None:
        params["owner_id"] = int(owner_id)
    if domain:
        params["domain"] = domain.lstrip("@")
    owns = client is None
    http = client or httpx.Client(timeout=30)
    try:
        response = http.get(f"{API}/wall.get", params=params)
        response.raise_for_status()
        payload = response.json()
    finally:
        if owns:
            http.close()
    if "error" in payload:
        err = payload["error"]
        raise RuntimeError(f"VK API {err.get('error_code')}: {err.get('error_msg')}")
    items = (payload.get("response") or {}).get("items") or []
    return [_post(item) for item in items if isinstance(item, dict)]


def resolve_screen_name(token: str, screen_name: str, *, client: httpx.Client | None = None) -> tuple[str, int] | None:
    """Return (type, object_id) for a public screen name."""
    owns = client is None
    http = client or httpx.Client(timeout=30)
    try:
        response = http.get(
            f"{API}/utils.resolveScreenName",
            params={"access_token": token, "v": API_VERSION, "screen_name": screen_name.lstrip("@")},
        )
        response.raise_for_status()
        payload = response.json()
    finally:
        if owns:
            http.close()
    if "error" in payload:
        err = payload["error"]
        raise RuntimeError(f"VK API {err.get('error_code')}: {err.get('error_msg')}")
    data = payload.get("response") or {}
    if not data:
        return None
    return str(data.get("type")), int(data["object_id"])


def _post(item: dict) -> VkPost:
    text = (item.get("text") or "").strip()
    # copy/repost: prefer original text when the wrapper is empty
    copy = item.get("copy_history") or []
    if not text and copy and isinstance(copy[0], dict):
        text = (copy[0].get("text") or "").strip()
    links = _links(text)
    likes = None
    if isinstance(item.get("likes"), dict):
        likes = item["likes"].get("count")
    views = None
    if isinstance(item.get("views"), dict):
        views = item["views"].get("count")
    return VkPost(
        owner_id=int(item["owner_id"]),
        post_id=int(item["id"]),
        text=text,
        published_at=parse_unix(item.get("date")),
        likes=likes,
        views=views,
        links=links,
        is_pinned=bool(item.get("is_pinned")),
    )


def _links(text: str) -> list[str]:
    import re

    return re.findall(r"https?://[^\s<>\"']+", text or "")
