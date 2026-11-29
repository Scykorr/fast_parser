"""Public HTML for open VK communities (no login, no API key).

1. m.vk.com/<screen> — when the mobile page still embeds posts in HTML.
2. Official community widget ``vk.com/widget_community.php`` — public embed
   of the same open wall (needs numeric ``group_id``). Used when m.vk.com only
   returns an SPA shell without posts (common from non-RU IPs).

No undocumented APIs, no captcha/login bypasses. Service ``wall.get`` lives
in ``vk.api`` and stays opt-in via settings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape

import httpx

from fast_parser.vk.api import VkPost
from fast_parser.vk.posts import parse_unix

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


@dataclass
class WebWall:
    alive: bool
    title: str
    screen_name: str | None
    owner_id: int | None
    posts: list[VkPost]
    source: str  # mvk | widget | empty


def fetch_public_wall(
    *,
    screen_name: str | None = None,
    group_id: int | None = None,
    client: httpx.Client | None = None,
) -> WebWall:
    owns = client is None
    http = client or httpx.Client(
        headers={"User-Agent": _USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"},
        follow_redirects=True,
        timeout=30,
    )
    try:
        if screen_name:
            wall = _try_mvk(screen_name.lstrip("@"), http)
            if wall.alive and wall.posts:
                return wall
        if group_id:
            return _widget(int(group_id), http, screen_name=screen_name)
        if screen_name:
            return WebWall(
                alive=False,
                title="",
                screen_name=screen_name.lstrip("@"),
                owner_id=None,
                posts=[],
                source="empty",
            )
        raise ValueError("нужен screen_name или group_id")
    finally:
        if owns:
            http.close()


def parse_mvk_html(html: str, *, screen_name: str | None = None) -> WebWall:
    """Parse classic m.vk.com wall markup when posts are present in HTML."""
    posts = _parse_wall_items(html)
    title = _title_from_html(html)
    owner = posts[0].owner_id if posts else _owner_from_html(html)
    alive = bool(posts) or ("wall_item" in html and "pi_text" in html)
    return WebWall(
        alive=alive and bool(posts),
        title=title,
        screen_name=screen_name,
        owner_id=owner,
        posts=posts,
        source="mvk",
    )


def parse_widget_html(html: str, *, group_id: int, screen_name: str | None = None) -> WebWall:
    name = re.search(r'class="wcommunity_name_link"[^>]*>([^<]+)', html)
    screen = re.search(r'class="wcommunity_name_link"[^>]*href="https://vk\.com/([^"]+)"', html)
    posts: list[VkPost] = []
    for block in re.split(r'(?=<div class="wcommunity_post")', html):
        if 'class="wcommunity_post"' not in block:
            continue
        ident = re.search(r'href="/wall(-?\d+)_(\d+)"', block)
        if not ident:
            continue
        owner_id = int(ident.group(1))
        post_id = int(ident.group(2))
        text_html = re.search(
            r'class="wall_post_text"[^>]*>(.*?)</div>',
            block,
            re.DOTALL,
        )
        text = _html_to_text(text_html.group(1) if text_html else "")
        date_raw = re.search(r'class="wcommunity_post_date"[^>]*>([^<]+)', block)
        published = _parse_widget_date(date_raw.group(1) if date_raw else None)
        posts.append(
            VkPost(
                owner_id=owner_id,
                post_id=post_id,
                text=text,
                published_at=published,
                links=_links(text),
            )
        )
    posts.sort(key=lambda item: item.post_id)
    return WebWall(
        alive=bool(posts),
        title=(name.group(1).strip() if name else ""),
        screen_name=(screen.group(1) if screen else screen_name),
        owner_id=-abs(group_id),
        posts=posts,
        source="widget",
    )


def _try_mvk(screen_name: str, http: httpx.Client) -> WebWall:
    response = http.get(f"https://m.vk.com/{screen_name}")
    response.raise_for_status()
    return parse_mvk_html(response.text, screen_name=screen_name)


def _widget(group_id: int, http: httpx.Client, *, screen_name: str | None) -> WebWall:
    response = http.get(
        "https://vk.com/widget_community.php",
        params={"gid": group_id, "mode": 4, "width": 500},
    )
    response.raise_for_status()
    return parse_widget_html(response.text, group_id=group_id, screen_name=screen_name)


def _parse_wall_items(html: str) -> list[VkPost]:
    posts: list[VkPost] = []
    for match in re.finditer(
        r'data-post-id="(-?\d+)_(\d+)"(.*?)(?=data-post-id="|$)',
        html,
        re.DOTALL,
    ):
        owner_id = int(match.group(1))
        post_id = int(match.group(2))
        chunk = match.group(0)
        text_html = re.search(r'class="pi_text"[^>]*>(.*?)</div>', chunk, re.DOTALL)
        if not text_html:
            text_html = re.search(r'class="wall_post_text"[^>]*>(.*?)</div>', chunk, re.DOTALL)
        text = _html_to_text(text_html.group(1) if text_html else "")
        ts = re.search(r'data-unixtime="(\d+)"', chunk)
        published = parse_unix(int(ts.group(1))) if ts else None
        posts.append(
            VkPost(
                owner_id=owner_id,
                post_id=post_id,
                text=text,
                published_at=published,
                links=_links(text),
            )
        )
    # alternate: wall-OID_PID links with nearby text
    if not posts:
        for match in re.finditer(r'wall(-?\d+)_(\d+)', html):
            owner_id = int(match.group(1))
            post_id = int(match.group(2))
            if any(p.post_id == post_id and p.owner_id == owner_id for p in posts):
                continue
            start = max(0, match.start() - 50)
            chunk = html[start : match.start() + 800]
            text_html = re.search(r'class="pi_text"[^>]*>(.*?)</div>', chunk, re.DOTALL)
            text = _html_to_text(text_html.group(1) if text_html else "")
            if not text:
                continue
            posts.append(
                VkPost(
                    owner_id=owner_id,
                    post_id=post_id,
                    text=text,
                    published_at=None,
                    links=_links(text),
                )
            )
    posts.sort(key=lambda item: item.post_id)
    return posts


def _owner_from_html(html: str) -> int | None:
    match = re.search(r'wall(-?\d+)_\d+', html)
    return int(match.group(1)) if match else None


def _title_from_html(html: str) -> str:
    match = re.search(r"<title>(.*?)</title>", html, re.DOTALL | re.IGNORECASE)
    if not match:
        return ""
    title = unescape(re.sub(r"<.*?>", "", match.group(1))).strip()
    for suffix in (" | VK", " | ВКонтакте", " – VK", " — VK"):
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
    return title


def _html_to_text(raw: str) -> str:
    text = raw.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = re.sub(r"<img[^>]*alt=\"([^\"]*)\"[^>]*>", r"\1", text)
    text = re.sub(r"<.*?>", "", text)
    return unescape(text).strip()


def _links(text: str) -> list[str]:
    return re.findall(r"https?://[^\s<>\"']+", text or "")


def _parse_widget_date(raw: str | None) -> datetime | None:
    """Best-effort English widget dates; missing tz → UTC noon."""
    if not raw:
        return None
    text = unescape(raw).replace("\xa0", " ").strip()
    # "27 November 2026 at 3:14" / "Yesterday at 2:56" / "Today at 11:07"
    try:
        from datetime import timedelta

        now = datetime.now(tz=timezone.utc)
        lower = text.lower()
        if lower.startswith("today"):
            return now.replace(second=0, microsecond=0)
        if lower.startswith("yesterday"):
            return (now - timedelta(days=1)).replace(second=0, microsecond=0)
        match = re.match(
            r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\s+at\s+(\d{1,2}):(\d{2})",
            text,
        )
        if match:
            months = {
                "january": 1,
                "february": 2,
                "march": 3,
                "april": 4,
                "may": 5,
                "june": 6,
                "july": 7,
                "august": 8,
                "september": 9,
                "october": 10,
                "november": 11,
                "december": 12,
            }
            month = months.get(match.group(2).lower())
            if month:
                return datetime(
                    int(match.group(3)),
                    month,
                    int(match.group(1)),
                    int(match.group(4)),
                    int(match.group(5)),
                    tzinfo=timezone.utc,
                )
    except Exception:
        return None
    return None
