"""Detect source kind from a user-supplied URL or @handle."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx

from fast_parser.config import AppSettings
from fast_parser.rss.client import open_client, request_timeout
from fast_parser.rss.parser import FeedParseError, parse_feed

TELEGRAM_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?(@?[A-Za-z][\w]{3,})"
    r"|^@([A-Za-z][\w]{3,})$",
    re.I,
)
VK_RE = re.compile(
    r"(?:https?://)?(?:m\.)?vk\.com/(club\d+|public\d+|[\w.\-]+)",
    re.I,
)
RSS_HINT_RE = re.compile(r"\.(rss|xml|atom)(/|$)|/(feed|rss|atom)(/|$)", re.I)
LINK_ALT_RE = re.compile(
    r"""<link[^>]+rel=["'][^"']*alternate[^"']*["'][^>]*>""",
    re.I,
)
HREF_TYPE_RE = re.compile(
    r"""href=["']([^"']+)["'][^>]*type=["']([^"']+)["']|type=["']([^"']+)["'][^>]*href=["']([^"']+)["']""",
    re.I,
)


@dataclass
class PreviewItem:
    title: str
    url: str
    published_at: str | None = None
    summary: str | None = None


@dataclass
class DetectedSource:
    kind: str  # rss | telegram | vk | html
    url: str
    site: str
    suggested_id: str
    suggested_name: str
    suggested_type: str = "сайт"
    suggested_role: str = "media"
    region: str | None = None
    region_code: str | None = None
    federal_district: str | None = None
    feed_url: str | None = None
    telegram_username: str | None = None
    vk_screen_name: str | None = None
    html_list_url: str | None = None
    preview: list[PreviewItem] = field(default_factory=list)
    notes: str | None = None
    confidence: float = 0.5


def detect_url(raw: str, settings: AppSettings | None = None) -> DetectedSource:
    """Classify a URL/handle and optionally fetch a short preview (async via sync client)."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Пустая ссылка")
    tg = _telegram(text)
    if tg:
        return tg
    vk = _vk(text)
    if vk:
        return vk
    url = _normalize_http(text)
    settings = settings or AppSettings()
    return _asyncio_detect(url, settings)


def _asyncio_detect(url: str, settings: AppSettings) -> DetectedSource:
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_detect_http(url, settings))
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _detect_http(url, settings)).result()


async def _detect_http(url: str, settings: AppSettings) -> DetectedSource:
    async with open_client(settings) as client:
        if RSS_HINT_RE.search(url):
            feed = await _try_feed(client, settings, url)
            if feed:
                return feed
        # Try page itself, then common feed paths and <link rel=alternate>.
        html, final_url = await _fetch_text(client, settings, url)
        if html:
            for candidate in _feed_candidates(final_url or url, html):
                feed = await _try_feed(client, settings, candidate)
                if feed:
                    return feed
            # Sitemap news hint
            for path in ("/sitemap.xml", "/news-sitemap.xml", "/sitemap_news.xml"):
                sm = urljoin(final_url or url, path)
                feed = await _try_feed(client, settings, sm)
                if feed and feed.preview:
                    return feed
            return _html_site(final_url or url, html)
        # Last resort: treat as HTML list URL even if fetch failed.
        return DetectedSource(
            kind="html",
            url=url,
            site=_origin(url),
            suggested_id=_slug_id(url),
            suggested_name=_hostname(url),
            html_list_url=url,
            notes="Сайт без подтверждённого RSS; будет обход HTML",
            confidence=0.3,
        )


async def _try_feed(client: httpx.AsyncClient, settings: AppSettings, url: str) -> DetectedSource | None:
    try:
        response = await client.get(
            url,
            headers={"Accept": settings.http.accept},
            timeout=request_timeout(settings, read=12.0),
        )
    except Exception:
        return None
    if response.status_code >= 400:
        return None
    try:
        items = parse_feed(response.content, naive_timezone=settings.dates.naive_timezone)
    except FeedParseError:
        return None
    preview = [
        PreviewItem(
            title=item.title or item.url,
            url=item.url,
            published_at=item.published_at.isoformat() if item.published_at else None,
            summary=(item.summary or "")[:240] or None,
        )
        for item in items[:10]
    ]
    return DetectedSource(
        kind="rss",
        url=str(response.url),
        site=_origin(str(response.url)),
        suggested_id=_slug_id(str(response.url)),
        suggested_name=_hostname(str(response.url)),
        feed_url=str(response.url),
        preview=preview,
        notes=f"RSS/Atom, записей в превью: {len(preview)}",
        confidence=0.95 if preview else 0.7,
    )


def _html_site(url: str, html: str) -> DetectedSource:
    from fast_parser.html_site.listing import discover_article_links

    links = discover_article_links(url, html)[:10]
    preview = [PreviewItem(title=title or href, url=href) for href, title in links]
    return DetectedSource(
        kind="html",
        url=url,
        site=_origin(url),
        suggested_id=_slug_id(url),
        suggested_name=_hostname(url),
        html_list_url=url,
        preview=preview,
        notes="Сайт без RSS: обход ленты HTML",
        confidence=0.6 if preview else 0.4,
    )


def _telegram(text: str) -> DetectedSource | None:
    match = TELEGRAM_RE.search(text.strip())
    if not match:
        return None
    username = (match.group(1) or match.group(2) or "").lstrip("@")
    if not username or username.lower() in {"joinchat", "addstickers", "share", "proxy"}:
        return None
    return DetectedSource(
        kind="telegram",
        url=f"https://t.me/s/{username}",
        site=f"https://t.me/{username}",
        suggested_id=f"tg_{username.lower()}",
        suggested_name=f"Telegram @{username}",
        suggested_type="telegram",
        suggested_role="media",
        telegram_username=f"@{username}",
        preview=[],
        notes="Telegram-канал (публичное превью t.me/s)",
        confidence=0.9,
    )


def _vk(text: str) -> DetectedSource | None:
    match = VK_RE.search(text.strip())
    if not match:
        return None
    screen = match.group(1)
    return DetectedSource(
        kind="vk",
        url=f"https://vk.com/{screen}",
        site=f"https://vk.com/{screen}",
        suggested_id=f"vk_{screen.lower().replace('.', '_')}",
        suggested_name=f"VK {screen}",
        suggested_type="vk",
        suggested_role="media",
        vk_screen_name=screen,
        preview=[],
        notes="VK-паблик (публичный HTML)",
        confidence=0.9,
    )


def _feed_candidates(page_url: str, html: str) -> list[str]:
    found: list[str] = []
    for tag in LINK_ALT_RE.findall(html or ""):
        m = HREF_TYPE_RE.search(tag)
        if not m:
            continue
        href = m.group(1) or m.group(4)
        typ = (m.group(2) or m.group(3) or "").lower()
        if href and ("rss" in typ or "atom" in typ or "xml" in typ):
            found.append(urljoin(page_url, href))
    base = page_url.rstrip("/")
    for path in ("/rss", "/rss.xml", "/feed", "/feed/", "/atom.xml", "/news/rss", "/rss/news"):
        found.append(urljoin(base + "/", path.lstrip("/")))
    # Dedupe preserve order
    seen: set[str] = set()
    out: list[str] = []
    for item in found:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


async def _fetch_text(client: httpx.AsyncClient, settings: AppSettings, url: str) -> tuple[str | None, str | None]:
    try:
        response = await client.get(url, timeout=request_timeout(settings, read=15.0))
    except Exception:
        return None, None
    if response.status_code >= 400:
        return None, None
    ctype = (response.headers.get("content-type") or "").lower()
    if "xml" in ctype or "rss" in ctype or "atom" in ctype:
        return None, str(response.url)
    return response.text, str(response.url)


def _normalize_http(text: str) -> str:
    if re.match(r"^https?://", text, re.I):
        return text
    return "https://" + text.lstrip("/")


def _origin(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme:
        return url
    return f"{parsed.scheme}://{parsed.netloc}"


def _hostname(url: str) -> str:
    host = urlparse(url).netloc or url
    return host.removeprefix("www.")


def _slug_id(url: str) -> str:
    host = _hostname(url)
    slug = re.sub(r"[^a-z0-9]+", "_", host.lower()).strip("_")
    return (slug or "site")[:48]
