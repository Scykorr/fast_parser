"""Discover article links on a news listing / sitemap page."""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser

# Path fragments typical for news CMS (Bitrix, WP, Drupal, Tilda, gov portals).
ARTICLE_PATH_RE = re.compile(
    r"""(?ix)
    /(news|novosti|press|pressa|media|articles?|publication|publikac|
      posts?|story|stories|material|materials|lenta|feed|blog|
      events?|announcements?|soobshcheniya|soobshhenija)/
    |/\d{4}/\d{2}/\d{2}/
    |/\d{4}/\d{2}/
    |[?&](?:ELEMENT_ID|ID|id)=\d+
    |/node/\d+
    |/item/\d+
    """
)
BAD_PATH_RE = re.compile(
    r"""(?ix)
    /(tag|tags|category|categories|rubric|author|authors|user|login|search|
      cart|basket|static|assets|css|js|img|image|images|upload|uploads|
      wp-admin|wp-json|xmlrpc|cdn-cgi)/
    |\.(?:css|js|png|jpe?g|gif|svg|webp|ico|pdf|zip|mp4|mp3)(?:$|\?)
    """
)
DATE_IN_URL_RE = re.compile(r"/(20\d{2})/(\d{2})/(\d{2})/")


def discover_article_links(page_url: str, html: str, *, limit: int = 80) -> list[tuple[str, str]]:
    """Return (absolute_url, title) candidates from a listing page."""
    tree = HTMLParser(html or "")
    base_host = urlparse(page_url).netloc
    scored: list[tuple[float, str, str]] = []
    seen: set[str] = set()
    for node in tree.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:")):
            continue
        absolute = urljoin(page_url, href)
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc and base_host and parsed.netloc != base_host:
            # Allow www <-> apex
            if parsed.netloc.removeprefix("www.") != base_host.removeprefix("www."):
                continue
        path = parsed.path or "/"
        if BAD_PATH_RE.search(path):
            continue
        key = absolute.split("#", 1)[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        title = " ".join((node.text(separator=" ") or "").split())
        score = _score(path, title, absolute)
        if score <= 0:
            continue
        scored.append((score, absolute, title))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [(url, title) for _, url, title in scored[:limit]]


def discover_from_sitemap(xml_text: str, *, limit: int = 100) -> list[tuple[str, str]]:
    urls: list[tuple[str, str]] = []
    for match in re.finditer(r"<loc>\s*([^<\s]+)\s*</loc>", xml_text or "", re.I):
        loc = match.group(1).strip()
        if not loc:
            continue
        path = urlparse(loc).path or "/"
        if BAD_PATH_RE.search(path):
            continue
        if ARTICLE_PATH_RE.search(path) or DATE_IN_URL_RE.search(path):
            urls.append((loc, ""))
        if len(urls) >= limit:
            break
    return urls


def pagination_urls(page_url: str, html: str, *, max_pages: int = 3) -> list[str]:
    """Find a few next-page URLs for common CMS pagers."""
    tree = HTMLParser(html or "")
    found: list[str] = []
    seen = {page_url}
    for sel in (
        "a[rel=next]",
        ".pagination a",
        ".pager a",
        ".nav-links a",
        "a.page-numbers",
        "a.next",
    ):
        for node in tree.css(sel):
            href = (node.attributes.get("href") or "").strip()
            text = (node.text() or "").strip().lower()
            if not href:
                continue
            if text in {"следующая", "далее", "next", "›", "»"} or "page" in href or "PAGEN" in href:
                absolute = urljoin(page_url, href)
                if absolute not in seen:
                    seen.add(absolute)
                    found.append(absolute)
            if len(found) >= max_pages:
                return found
    # Bitrix-style ?PAGEN_1=N
    if "PAGEN_" in page_url or "page=" in page_url:
        return found
    for n in range(2, max_pages + 2):
        if "?" in page_url:
            candidate = f"{page_url}&PAGEN_1={n}"
        else:
            candidate = f"{page_url.rstrip('/')}/page/{n}/"
        if candidate not in seen:
            found.append(candidate)
    return found[:max_pages]


def url_published_hint(url: str) -> datetime | None:
    match = DATE_IN_URL_RE.search(urlparse(url).path or "")
    if not match:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _score(path: str, title: str, url: str) -> float:
    score = 0.0
    if ARTICLE_PATH_RE.search(path):
        score += 3.0
    if DATE_IN_URL_RE.search(path):
        score += 2.5
    depth = path.count("/")
    if 2 <= depth <= 6:
        score += 0.5
    if re.search(r"/\d{4,}/?$", path) or re.search(r"-\d{4,}/?$", path):
        score += 1.5
    if title and len(title) > 20:
        score += 1.0
    if title and len(title) > 40:
        score += 0.5
    # Prefer longer paths that look like slugs
    if re.search(r"/[a-z0-9\-]{12,}/?$", path, re.I):
        score += 1.0
    if path.rstrip("/") in {"", "/news", "/novosti", "/press"}:
        score -= 2.0
    return score
