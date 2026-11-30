"""HTML → plain article text. Site rules first, then JSON-LD / __NEXT_DATA__, then trafilatura."""

from __future__ import annotations

import json
import logging
import re
from typing import Protocol
from urllib.parse import urlsplit

from fast_parser.textutil import normalize_ws

log = logging.getLogger(__name__)

_ANTIBOT_MARKERS = (
    "js-challenge",
    "servicepipe.tech",
    "cf-challenge",
    "challenges.cloudflare.com",
    "captcha-delivery",
    "access denied",
    "checking your browser",
)

# Host → CSS selectors tried in order (first long enough hit wins).
_HOST_SELECTORS: dict[str, tuple[str, ...]] = {
    "tass.ru": (
        ".text-block",
        ".news-content",
        ".news-header__lead",
        '[itemprop="articleBody"]',
        "article",
    ),
    "ria.ru": (
        ".article__text",
        ".article__body",
        '[itemprop="articleBody"]',
        "article",
    ),
    "rg.ru": (
        '[itemprop="articleBody"]',
        ".PageContentCommonNews_text__AV9nY",
        ".b-material-wrapper__text",
        "article",
    ),
    "interfax.ru": (
        '[itemprop="articleBody"]',
        ".articleBody",
        ".textMargin",
        "article",
    ),
    "www.interfax.ru": (
        '[itemprop="articleBody"]',
        ".articleBody",
        "article",
    ),
    "kommersant.ru": (
        ".doc-text-block",
        ".article_text_wrapper",
        ".doc-content__text-block",
        '[itemprop="articleBody"]',
        "article",
    ),
    "www.kommersant.ru": (
        ".doc-text-block",
        ".article_text_wrapper",
        ".doc-content__text-block",
        "article",
    ),
    "iz.ru": (
        ".text-article__body",
        ".m-big_with_photo",
        '[itemprop="articleBody"]',
        "article",
    ),
}

_GENERIC_SELECTORS = (
    '[itemprop="articleBody"]',
    "article .text",
    "article",
    "main article",
    "main",
)

_MIN_QUICK = 400


class TextExtractor(Protocol):
    def extract(self, html: str, url: str) -> str | None:
        """Return plain article text, or None when nothing usable was found."""


class PageExtractor:
    """Article text from the page with host-specific rules and structured-data fallbacks."""

    def extract(self, html: str, url: str) -> str | None:
        if not html or not html.strip():
            return None
        if looks_like_antibot(html):
            log.info("страница похожа на антибот/challenge: %s", url)
            return None

        host = _host(url)
        candidates: list[str] = []

        for text in (
            _from_json_ld(html),
            _from_next_data(html),
            _from_selectors(html, host),
            _article_text(html),
        ):
            if text and len(text) >= _MIN_QUICK:
                candidates.append(text)

        best = max(candidates, key=len) if candidates else None

        slow = TrafilaturaExtractor().extract(html, url)
        if slow and (best is None or len(slow) > len(best)):
            return slow
        return best or slow


def looks_like_antibot(html: str) -> bool:
    sample = html[:8000].casefold()
    if len(html) < 4000 and any(mark in sample for mark in _ANTIBOT_MARKERS):
        return True
    hits = sum(1 for mark in _ANTIBOT_MARKERS if mark in sample)
    return hits >= 2 and len(html) < 20_000


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.").lower()


def _html_parser(html: str):
    try:
        from selectolax.lexbor import LexborHTMLParser

        return LexborHTMLParser(html)
    except Exception:
        try:
            from selectolax.parser import HTMLParser

            return HTMLParser(html)
        except Exception:
            return None


def _from_selectors(html: str, host: str) -> str | None:
    tree = _html_parser(html)
    if tree is None:
        return None
    for node in tree.css("script, style, noscript, nav, footer, header, form, aside"):
        try:
            node.decompose()
        except Exception:
            pass
    selectors = list(_HOST_SELECTORS.get(host, ())) + list(_GENERIC_SELECTORS)
    best = ""
    for sel in selectors:
        try:
            node = tree.css_first(sel)
        except Exception:
            continue
        if node is None:
            continue
        text = normalize_ws(node.text(separator=" ") or "")
        if len(text) > len(best):
            best = text
    return best or None


def _article_text(html: str) -> str | None:
    return _from_selectors(html, "")


def _from_json_ld(html: str) -> str | None:
    best = ""
    for match in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.I | re.S,
    ):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for item in _walk_ld(data):
            body = _normalize_body(item.get("articleBody"))
            if len(body) > len(best):
                best = body
    return best or None


def _walk_ld(node) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_walk_ld(item))
        return found
    if not isinstance(node, dict):
        return found
    types = node.get("@type")
    labels = {types} if isinstance(types, str) else set(types or [])
    if labels & {"NewsArticle", "Article", "ReportageNewsArticle", "BlogPosting"}:
        found.append(node)
    if "@graph" in node:
        found.extend(_walk_ld(node["@graph"]))
    return found


def _from_next_data(html: str) -> str | None:
    match = re.search(r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', html, flags=re.I | re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    body = _deep_find_body(data)
    return body or None


def _deep_find_body(node, depth: int = 0) -> str:
    if depth > 14 or node is None:
        return ""
    best = ""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"articleBody", "bodyText", "fullText", "text_html", "content_html"}:
                text = _normalize_body(value)
                if len(text) > len(best):
                    best = text
            elif key in {"blocks", "paragraphs", "content"} and isinstance(value, list):
                joined = _blocks_to_text(value)
                if len(joined) > len(best):
                    best = joined
            else:
                found = _deep_find_body(value, depth + 1)
                if len(found) > len(best):
                    best = found
    elif isinstance(node, list):
        for item in node:
            found = _deep_find_body(item, depth + 1)
            if len(found) > len(best):
                best = found
    return best


def _blocks_to_text(blocks: list) -> str:
    parts: list[str] = []
    for item in blocks:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            for key in ("text", "html", "content", "value", "articleBody"):
                if key in item:
                    parts.append(_normalize_body(item[key]))
                    break
            else:
                parts.append(_deep_find_body(item, depth=10))
    return normalize_ws(" ".join(p for p in parts if p))


def _normalize_body(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return normalize_ws(" ".join(_normalize_body(item) for item in value if item))
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    if "<" in text and ">" in text:
        tree = _html_parser(f"<div>{text}</div>")
        if tree is not None:
            root = tree.css_first("div") or tree.body or tree
            text = root.text(separator=" ") if root is not None else text
    return normalize_ws(text)


class TrafilaturaExtractor:
    """Lazy wrapper so tests and `--help` do not pay the import unless needed."""

    def extract(self, html: str, url: str) -> str | None:
        import warnings

        warnings.filterwarnings(
            "ignore",
            message="SOCKS support in urllib3 requires the installation of optional dependencies",
        )
        import trafilatura

        text = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_tables=False,
            favor_precision=True,
        )
        if text is None:
            return None
        cleaned = text.strip()
        return cleaned or None
