"""Extract article fields from an HTML page (meta, JSON-LD, CMS heuristics)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from fast_parser.dates import parse_datetime
from fast_parser.textutil import html_to_text

try:
    import trafilatura
except ImportError:  # pragma: no cover
    trafilatura = None


@dataclass
class HtmlArticle:
    url: str
    title: str
    text: str
    summary: str = ""
    authors: list[str] = field(default_factory=list)
    published_at: datetime | None = None
    categories: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    region_hint: str | None = None


def extract_article(url: str, html: str, *, naive_timezone: str = "Europe/Moscow") -> HtmlArticle:
    tree = HTMLParser(html or "")
    title = _title(tree) or url
    published = _published(tree, naive_timezone)
    authors = _authors(tree)
    categories = _categories(tree)
    summary = _meta(tree, "description") or _meta(tree, "og:description") or ""
    images = _images(tree, url)
    text = _body_text(html, tree)
    region = _meta(tree, "geo.region") or _meta(tree, "article:section")
    links = _content_links(tree, url)
    return HtmlArticle(
        url=url,
        title=title.strip(),
        text=text.strip(),
        summary=summary.strip(),
        authors=authors,
        published_at=published,
        categories=categories,
        images=images,
        links=links,
        region_hint=region,
    )


def _title(tree: HTMLParser) -> str:
    for sel in (
        "meta[property='og:title']",
        "meta[name='twitter:title']",
        "h1",
        "title",
    ):
        node = tree.css_first(sel)
        if node is None:
            continue
        if sel.startswith("meta"):
            value = (node.attributes.get("content") or "").strip()
        else:
            value = (node.text(separator=" ") or "").strip()
        if value:
            return value
    return ""


def _meta(tree: HTMLParser, name: str) -> str:
    for attr in ("name", "property", "itemprop"):
        node = tree.css_first(f"meta[{attr}='{name}']")
        if node is not None:
            value = (node.attributes.get("content") or "").strip()
            if value:
                return value
    return ""


def _published(tree: HTMLParser, naive_timezone: str) -> datetime | None:
    candidates: list[str] = []
    for name in (
        "article:published_time",
        "og:published_time",
        "pubdate",
        "publish-date",
        "date",
        "DC.date",
    ):
        value = _meta(tree, name)
        if value:
            candidates.append(value)
    for sel in ("time[datetime]", "time", "[itemprop=datePublished]"):
        for node in tree.css(sel):
            value = (node.attributes.get("datetime") or node.attributes.get("content") or node.text() or "").strip()
            if value:
                candidates.append(value)
    for blob in _json_ld(tree):
        for key in ("datePublished", "dateCreated", "uploadDate"):
            if isinstance(blob.get(key), str):
                candidates.append(blob[key])
    for raw in candidates:
        parsed = parse_datetime(raw, naive_timezone=naive_timezone)
        if parsed is not None:
            return parsed
    return None


def _authors(tree: HTMLParser) -> list[str]:
    found: list[str] = []
    for name in ("author", "article:author", "byl"):
        value = _meta(tree, name)
        if value and value not in found:
            found.append(value)
    for sel in ("[itemprop=author]", ".author", ".byline"):
        for node in tree.css(sel):
            text = " ".join((node.text(separator=" ") or "").split())
            if text and text not in found and len(text) < 120:
                found.append(text)
    for blob in _json_ld(tree):
        author = blob.get("author")
        if isinstance(author, str) and author not in found:
            found.append(author)
        elif isinstance(author, dict):
            name = author.get("name")
            if isinstance(name, str) and name not in found:
                found.append(name)
        elif isinstance(author, list):
            for item in author:
                if isinstance(item, str) and item not in found:
                    found.append(item)
                elif isinstance(item, dict) and isinstance(item.get("name"), str):
                    if item["name"] not in found:
                        found.append(item["name"])
    return found[:5]


def _categories(tree: HTMLParser) -> list[str]:
    found: list[str] = []
    for name in ("article:section", "article:tag", "keywords"):
        value = _meta(tree, name)
        if value:
            for part in re.split(r"[,;|]", value):
                part = part.strip()
                if part and part not in found:
                    found.append(part)
    for blob in _json_ld(tree):
        for key in ("articleSection", "keywords"):
            value = blob.get(key)
            if isinstance(value, str):
                for part in re.split(r"[,;|]", value):
                    part = part.strip()
                    if part and part not in found:
                        found.append(part)
            elif isinstance(value, list):
                for part in value:
                    if isinstance(part, str) and part not in found:
                        found.append(part)
    return found[:12]


def _images(tree: HTMLParser, page_url: str) -> list[str]:
    found: list[str] = []
    for name in ("og:image", "twitter:image"):
        value = _meta(tree, name)
        if value:
            found.append(urljoin(page_url, value))
    for node in tree.css("article img[src], .content img[src], .news-detail img[src]"):
        src = (node.attributes.get("src") or "").strip()
        if src:
            found.append(urljoin(page_url, src))
        if len(found) >= 8:
            break
    # Dedupe
    out: list[str] = []
    seen: set[str] = set()
    for item in found:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _content_links(tree: HTMLParser, page_url: str) -> list[str]:
    out: list[str] = []
    for node in tree.css("article a[href], .content a[href], .news-detail a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if href.startswith(("http://", "https://")):
            out.append(href)
        elif href.startswith("/"):
            out.append(urljoin(page_url, href))
        if len(out) >= 20:
            break
    return out


def _body_text(html: str, tree: HTMLParser) -> str:
    if trafilatura is not None:
        extracted = trafilatura.extract(html, include_comments=False, include_tables=False) or ""
        if len(extracted) >= 200:
            return extracted
    for sel in (
        "article",
        "[itemprop=articleBody]",
        ".news-detail",
        ".article-body",
        ".entry-content",
        ".post-content",
        ".content__body",
        ".b-article",
        "main",
    ):
        node = tree.css_first(sel)
        if node is None:
            continue
        text = html_to_text(node.html or "")
        if len(text) >= 120:
            return text
    return html_to_text(html)[:20_000]


def _json_ld(tree: HTMLParser) -> list[dict]:
    blobs: list[dict] = []
    for node in tree.css("script[type='application/ld+json']"):
        raw = node.text() or ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            if data.get("@type") in {"NewsArticle", "Article", "BlogPosting", "WebPage"}:
                blobs.append(data)
            graph = data.get("@graph")
            if isinstance(graph, list):
                for item in graph:
                    if isinstance(item, dict):
                        blobs.append(item)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    blobs.append(item)
    return blobs
