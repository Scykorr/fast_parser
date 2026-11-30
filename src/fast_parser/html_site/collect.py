"""Incremental collect for HTML news sites (no RSS)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.config import AppSettings
from fast_parser.html_site.article import extract_article
from fast_parser.html_site.listing import discover_article_links, discover_from_sitemap, pagination_urls
from fast_parser.models import HtmlCursor, Source
from fast_parser.rss.client import open_client, request_timeout
from fast_parser.rss.parser import ParsedItem
from fast_parser.storage import upsert_article
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)


@dataclass
class HtmlCollectReport:
    sites: int = 0
    new: int = 0
    duplicate: int = 0
    skipped: int = 0
    error: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def collect_html_sites(
    settings: AppSettings,
    session: Session,
    *,
    since: datetime | None = None,
    limit_per_site: int = 40,
) -> HtmlCollectReport:
    sources = list(
        session.scalars(
            select(Source).where(
                Source.html_list_url.is_not(None),
                Source.html_check == "ok",
                Source.status != "disabled",
            )
        )
    )
    if not sources:
        return HtmlCollectReport()
    return _asyncio_run(_collect(settings, session, sources, since=since, limit_per_site=limit_per_site))


async def _collect(
    settings: AppSettings,
    session: Session,
    sources: list[Source],
    *,
    since: datetime | None,
    limit_per_site: int,
) -> HtmlCollectReport:
    report = HtmlCollectReport(sites=len(sources))
    concurrency = max(1, min(settings.http.max_concurrency, 6))
    sem = asyncio.Semaphore(concurrency)
    async with open_client(settings) as client:
        robots_cache: dict[str, RobotFileParser | None] = {}

        async def one(source: Source) -> None:
            async with sem:
                try:
                    await _collect_source(
                        settings,
                        session,
                        client,
                        source,
                        since=since,
                        limit=limit_per_site,
                        robots_cache=robots_cache,
                        report=report,
                    )
                except Exception as exc:
                    log.exception("html collect failed for %s", source.id)
                    report.error += 1
                    report.errors.append((source.id, str(exc)))

        await asyncio.gather(*(one(source) for source in sources))
    session.commit()
    return report


async def _collect_source(
    settings: AppSettings,
    session: Session,
    client: httpx.AsyncClient,
    source: Source,
    *,
    since: datetime | None,
    limit: int,
    robots_cache: dict[str, RobotFileParser | None],
    report: HtmlCollectReport,
) -> None:
    list_url = source.html_list_url or source.site
    if not list_url:
        return
    if not await _allowed(client, settings, list_url, robots_cache):
        report.skipped += 1
        return
    cursor = session.get(HtmlCursor, source.id)
    etag = cursor.etag if cursor else None
    last_modified = cursor.last_modified if cursor else None
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    response = await client.get(
        list_url,
        headers=headers,
        timeout=request_timeout(settings, read=settings.http.fulltext_read_timeout_seconds),
    )
    if response.status_code == 304:
        report.skipped += 1
        return
    if response.status_code >= 400:
        report.error += 1
        report.errors.append((source.id, f"HTTP {response.status_code}"))
        return
    html = response.text
    links = discover_article_links(str(response.url), html, limit=limit)
    # Optional sitemap boost
    for path in ("/sitemap_news.xml", "/news-sitemap.xml"):
        from urllib.parse import urljoin

        sm_url = urljoin(str(response.url), path)
        try:
            sm = await client.get(sm_url, timeout=request_timeout(settings, read=10.0))
            if sm.status_code < 400 and "<urlset" in sm.text[:500].lower():
                for loc, title in discover_from_sitemap(sm.text, limit=limit):
                    if (loc, title) not in links and all(loc != u for u, _ in links):
                        links.append((loc, title))
        except Exception:
            pass
    for page in pagination_urls(str(response.url), html, max_pages=2):
        try:
            if not await _allowed(client, settings, page, robots_cache):
                continue
            page_resp = await client.get(page, timeout=request_timeout(settings, read=12.0))
            if page_resp.status_code < 400:
                for loc, title in discover_article_links(str(page_resp.url), page_resp.text, limit=limit):
                    if all(loc != u for u, _ in links):
                        links.append((loc, title))
        except Exception:
            continue
        await asyncio.sleep(0.2)

    newest = cursor.newest_url if cursor else None
    seen_new_stop = False
    for href, title_hint in links[:limit]:
        if newest and href.rstrip("/") == newest.rstrip("/"):
            seen_new_stop = True
            break
        if not await _allowed(client, settings, href, robots_cache):
            report.skipped += 1
            continue
        try:
            art_resp = await client.get(
                href,
                timeout=request_timeout(settings, read=settings.http.fulltext_read_timeout_seconds),
            )
        except Exception as exc:
            report.error += 1
            report.errors.append((href, str(exc)))
            continue
        if art_resp.status_code >= 400:
            report.error += 1
            continue
        article = extract_article(
            str(art_resp.url),
            art_resp.text,
            naive_timezone=settings.dates.naive_timezone,
        )
        if since is not None and article.published_at is not None and article.published_at < since:
            report.skipped += 1
            continue
        item = ParsedItem(
            guid=None,
            url=article.url,
            title=article.title or title_hint or article.url,
            summary=article.summary,
            text=article.text,
            authors=list(article.authors),
            published_at=article.published_at,
            categories=list(article.categories),
            origin="html",
            language="ru",
            extra={"images": article.images, "links": article.links[:10]},
        )
        result = upsert_article(
            session,
            source_id=source.id,
            feed_id=None,
            item=item,
            language="ru",
            fulltext_min_chars=settings.collector.fulltext_min_chars,
        )
        if result.action == "new":
            report.new += 1
            if result.article is not None and len(result.article.text or "") >= settings.collector.fulltext_min_chars:
                result.article.fulltext_status = "ok"
        elif result.action == "updated":
            report.new += 1
        else:
            report.duplicate += 1
        await asyncio.sleep(0.15)

    if cursor is None:
        cursor = HtmlCursor(source_id=source.id)
        session.add(cursor)
    cursor.list_url = list_url
    cursor.etag = response.headers.get("etag")
    cursor.last_modified = response.headers.get("last-modified")
    cursor.last_success_at = utcnow()
    if links:
        cursor.newest_url = links[0][0]
    cursor.updated_at = utcnow()
    if seen_new_stop:
        report.skipped += 1
    session.flush()


async def _allowed(
    client: httpx.AsyncClient,
    settings: AppSettings,
    url: str,
    cache: dict[str, RobotFileParser | None],
) -> bool:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in cache:
        robots_url = f"{origin}/robots.txt"
        parser = RobotFileParser()
        try:
            resp = await client.get(robots_url, timeout=request_timeout(settings, read=5.0))
            if resp.status_code < 400:
                parser.parse(resp.text.splitlines())
                cache[origin] = parser
            else:
                cache[origin] = None
        except Exception:
            cache[origin] = None
    robots = cache.get(origin)
    if robots is None:
        return True
    ua = settings.http.user_agent.split("/")[0] or "*"
    try:
        return bool(robots.can_fetch(ua, url) or robots.can_fetch("*", url))
    except Exception:
        return True


def _asyncio_run(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()
