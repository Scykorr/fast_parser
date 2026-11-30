from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from fast_parser.catalog import load_merged_catalog
from fast_parser.config import AppSettings
from fast_parser.db import init_db
from fast_parser.rss.client import open_client
from fast_parser.rss.collector import FeedCursor, FetchOutcome, fetch_feed, host_locks
from fast_parser.rss.extract import TextExtractor
from fast_parser.schedule_util import since_datetime
from fast_parser.storage import (
    add_fetch_log,
    enabled_feeds,
    load_state,
    sync_catalog,
    touch_feed_state,
    upsert_article,
)
from fast_parser.urls import canonical_url

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    feeds_total: int = 0
    feeds_ok: int = 0
    feeds_not_modified: int = 0
    feeds_empty: int = 0
    feeds_error: int = 0
    items_fetched: int = 0
    items_new: int = 0
    items_duplicate: int = 0
    items_updated: int = 0
    items_skipped_before_since: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    telegram_mode: str = ""
    telegram_channels: int = 0
    telegram_new: int = 0
    telegram_skipped: int = 0
    telegram_duplicate: int = 0
    telegram_errors: int = 0
    vk_mode: str = ""
    vk_communities: int = 0
    vk_new: int = 0
    vk_skipped: int = 0
    vk_duplicate: int = 0
    vk_errors: int = 0
    html_sites: int = 0
    html_new: int = 0
    html_skipped: int = 0
    html_duplicate: int = 0
    html_errors: int = 0
    fulltext_ran: bool = False
    fulltext_ok: int = 0
    fulltext_failed: int = 0
    fulltext_skipped: int = 0
    fulltext_remaining: int = 0
    breaker_domains: int = 0


def open_session(settings: AppSettings) -> Session:
    paths = [settings.sources_path]
    if settings.regional_sources_path is not None:
        paths.append(settings.regional_sources_path)
    if getattr(settings, "vk_sources_path", None) is not None:
        paths.append(settings.vk_sources_path)
    if getattr(settings, "tg_public_sources_path", None) is not None:
        paths.append(settings.tg_public_sources_path)
    if getattr(settings, "extra_sources_path", None) is not None:
        paths.append(settings.extra_sources_path)
    user_path = getattr(settings, "user_sources_path", None)
    if user_path is not None and Path(user_path).exists():
        paths.append(user_path)
    catalog = load_merged_catalog(paths)
    factory = init_db(settings.database.url)
    session = factory()
    sync_catalog(
        session,
        catalog,
        skip_feed_urls=set(settings.collector.skip_feed_urls),
        skip_source_ids=set(settings.collector.skip_source_ids),
    )
    return session


def run_once(
    settings: AppSettings,
    *,
    since: date | None = None,
    process: bool = True,
    track_progress: bool = False,
) -> RunStats:
    floor = since_datetime(since)
    session = open_session(settings)
    try:
        from fast_parser.sentiment_hint import warn_if_sentiment_uncomputed

        warn_if_sentiment_uncomputed(session)

        async def _pass() -> RunStats:
            async with open_client(settings) as client:
                if track_progress:
                    from fast_parser.collect_progress import update_progress

                    update_progress(stage="feeds", message="Сбор лент…")
                stats = await collect_enabled(
                    settings,
                    session,
                    client=client,
                    since=floor,
                    track_progress=track_progress,
                )
                if settings.collector.fetch_fulltext:
                    if track_progress:
                        from fast_parser.collect_progress import update_progress

                        update_progress(stage="fulltext", current_source="", message="Догрузка полного текста…")
                    from fast_parser.rss.fulltext import drain_fulltext

                    report = await drain_fulltext(settings, session, client=client)
                    stats.fulltext_ran = True
                    stats.fulltext_ok = report.ok
                    stats.fulltext_failed = report.failed
                    stats.fulltext_skipped = report.skipped
                    stats.fulltext_remaining = report.remaining
                    stats.breaker_domains = report.breaker_domains
                return stats

        stats = _asyncio_run(_pass())
        if settings.telegram.enabled:
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(stage="telegram", message="Telegram…")
            from fast_parser.telegram.collect import collect_telegram

            try:
                telegram = collect_telegram(settings, session, since=floor)
            except Exception as exc:
                log.exception("telegram collect failed")
                stats.telegram_mode = "error"
                stats.telegram_errors = 1
                stats.errors.append(("telegram", str(exc)))
            else:
                stats.telegram_mode = telegram.mode
                stats.telegram_channels = telegram.channels
                stats.telegram_new = telegram.new
                stats.telegram_skipped = telegram.skipped
                stats.telegram_duplicate = telegram.duplicate
                stats.telegram_errors = telegram.error
                stats.errors.extend(telegram.errors)
                if track_progress:
                    from fast_parser.collect_progress import update_progress

                    update_progress(items_new=stats.items_new + telegram.new)
        if settings.vk.enabled:
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(stage="vk", message="VK…")
            from fast_parser.vk.collect import collect_vk

            try:
                vk = collect_vk(settings, session, since=floor)
            except Exception as exc:
                log.exception("vk collect failed")
                stats.vk_mode = "error"
                stats.vk_errors = 1
                stats.errors.append(("vk", str(exc)))
            else:
                stats.vk_mode = vk.mode
                stats.vk_communities = vk.communities
                stats.vk_new = vk.new
                stats.vk_skipped = vk.skipped
                stats.vk_duplicate = vk.duplicate
                stats.vk_errors = vk.error
                stats.errors.extend(vk.errors)
        if track_progress:
            from fast_parser.collect_progress import update_progress

            update_progress(stage="html", message="Сайты без RSS…")
        try:
            from fast_parser.html_site.collect import collect_html_sites

            html = collect_html_sites(settings, session, since=floor)
        except Exception as exc:
            log.exception("html collect failed")
            stats.html_errors = 1
            stats.errors.append(("html", str(exc)))
        else:
            stats.html_sites = html.sites
            stats.html_new = html.new
            stats.html_skipped = html.skipped
            stats.html_duplicate = html.duplicate
            stats.html_errors = html.error
            stats.errors.extend(html.errors)
            stats.items_new += html.new
            stats.items_duplicate += html.duplicate
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(items_new=stats.items_new)
    finally:
        session.close()
    if process and settings.pipeline.enabled:
        if track_progress:
            from fast_parser.collect_progress import update_progress

            update_progress(stage="process", current_source="", message="Обработка (рубрики/тональность)…")
        from fast_parser.process import process_pending

        process_pending(settings)
    if process:
        from fast_parser.cluster import run_clustering, settings_from_app

        cluster_cfg = settings_from_app(settings)
        if cluster_cfg.enabled:
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(stage="cluster", message="Кластеризация…")
            session = open_session(settings)
            try:
                run_clustering(session, cfg=cluster_cfg, only_missing=True)
            finally:
                session.close()
        from fast_parser.credibility import refresh_risk, weights_from_settings

        session = open_session(settings)
        try:
            # Only rows without a score yet — already labelled articles stay as-is.
            refresh_risk(session, weights=weights_from_settings(settings), only_unscored=True)
        finally:
            session.close()
    return stats


async def collect_enabled(
    settings: AppSettings,
    session: Session,
    *,
    client: httpx.AsyncClient | None = None,
    extractor: TextExtractor | None = None,
    since: datetime | None = None,
    track_progress: bool = False,
) -> RunStats:
    cursors = _cursors(session)
    log.info("collecting %s feeds", len(cursors))
    # Classification runs after the feeds and the fulltext queue, so a model load
    # cannot stall the HTTP phase. `extractor` is accepted for callers that used
    # to enrich pages inside the feed fetch.
    del extractor
    if track_progress:
        from fast_parser.collect_progress import update_progress

        update_progress(sources_total=len(cursors), sources_done=0, stage="feeds", message="Сбор лент…")
    semaphore = asyncio.Semaphore(max(settings.http.max_concurrency, 1))
    locks = host_locks(settings.http.per_host_concurrency)

    async def _run(http: httpx.AsyncClient) -> RunStats:
        async def one(cursor: FeedCursor) -> _FeedTally:
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(current_source=cursor.source_id or cursor.url)
            outcome = await fetch_feed(
                http,
                cursor,
                settings,
                semaphore=semaphore,
                host_locks=locks,
            )
            tally = _persist(
                session,
                outcome,
                settings.collector.fulltext_min_chars,
                since=since,
            )
            if track_progress:
                from fast_parser.collect_progress import bump_source_done

                bump_source_done(
                    current=cursor.source_id or cursor.url,
                    new=tally.new,
                    errors=1 if tally.error else 0,
                    duplicate=tally.duplicate,
                )
            return tally

        tallies = await asyncio.gather(*(one(cursor) for cursor in cursors))
        return _combine(tallies)

    if client is not None:
        return await _run(client)
    async with open_client(settings) as http:
        return await _run(http)


def _cursors(session: Session) -> list[FeedCursor]:
    cursors: list[FeedCursor] = []
    for feed in enabled_feeds(session):
        state = load_state(session, feed.id)
        cursors.append(
            FeedCursor(
                feed_id=feed.id,
                source_id=feed.source_id,
                url=feed.url,
                etag=state.etag if state else None,
                last_modified=state.last_modified if state else None,
            )
        )
    return cursors


@dataclass
class _FeedTally:
    status: str
    fetched: int = 0
    new: int = 0
    duplicate: int = 0
    updated: int = 0
    skipped_before_since: int = 0
    error: tuple[str, str] | None = None


def _persist(
    session: Session,
    outcome: FetchOutcome,
    fulltext_min_chars: int,
    *,
    since: datetime | None = None,
) -> _FeedTally:
    new = duplicate = updated = skipped = 0
    newest = None
    newest_guid = None
    newest_url = None
    state = load_state(session, outcome.feed_id)
    checkpoint = state.newest_published_at if state else None
    if outcome.status in {"success", "empty"}:
        for item in outcome.items:
            if since is not None and item.published_at is not None and item.published_at < since:
                skipped += 1
                continue
            # Already at/behind the per-feed checkpoint: skip re-upsert noise.
            if (
                checkpoint is not None
                and item.published_at is not None
                and item.published_at <= checkpoint
            ):
                duplicate += 1
                if newest is None or item.published_at > newest:
                    newest = item.published_at
                    newest_guid = item.guid
                    newest_url = canonical_url(item.url)
                continue
            result = upsert_article(
                session,
                source_id=outcome.source_id,
                feed_id=outcome.feed_id,
                item=item,
                language=item.language,
                fulltext_min_chars=fulltext_min_chars,
            )
            if item.published_at is not None and (newest is None or item.published_at > newest):
                newest = item.published_at
                newest_guid = item.guid
                newest_url = canonical_url(item.url)
            if result.action == "new":
                new += 1
            elif result.action == "updated":
                updated += 1
            else:
                duplicate += 1
    keep_validators = outcome.status in {"error", "not_modified"}
    touch_feed_state(
        session,
        feed_id=outcome.feed_id,
        status=outcome.status,
        http_status=outcome.http_status,
        error=outcome.error,
        etag=outcome.etag,
        last_modified=outcome.last_modified,
        items_seen=len(outcome.items),
        started_at=outcome.started_at,
        newest_published_at=newest,
        newest_guid=newest_guid,
        newest_url=newest_url,
        keep_validators=keep_validators,
    )
    add_fetch_log(
        session,
        feed_id=outcome.feed_id,
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
        status=outcome.status,
        http_status=outcome.http_status,
        error=outcome.error,
        items_fetched=len(outcome.items),
        items_new=new,
        items_duplicate=duplicate,
        items_updated=updated,
    )
    session.commit()
    return _FeedTally(
        status=outcome.status,
        fetched=len(outcome.items),
        new=new,
        duplicate=duplicate,
        updated=updated,
        skipped_before_since=skipped,
        error=(outcome.url, outcome.error or "") if outcome.status == "error" else None,
    )


def _asyncio_run(coro):
    """asyncio.run that still works when FastAPI TestClient already has a loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _combine(tallies: list[_FeedTally]) -> RunStats:
    stats = RunStats(feeds_total=len(tallies))
    for tally in tallies:
        stats.items_fetched += tally.fetched
        stats.items_new += tally.new
        stats.items_duplicate += tally.duplicate
        stats.items_updated += tally.updated
        stats.items_skipped_before_since += tally.skipped_before_since
        if tally.status == "success":
            stats.feeds_ok += 1
        elif tally.status == "not_modified":
            stats.feeds_not_modified += 1
        elif tally.status == "empty":
            stats.feeds_empty += 1
        else:
            stats.feeds_error += 1
            if tally.error:
                stats.errors.append(tally.error)
    return stats
