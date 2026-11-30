"""Queue that fills in article pages after the feed itself has already been stored.

A domain that keeps failing is paused. Its links stay pending and are tried again
on a later `fast-parser fulltext` or the next `run`. Soft extraction misses use
the same progressive backoff (15m → 1h → 6h → 24h), not an infinite loop.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from fast_parser.config import AppSettings
from fast_parser.models import Article, DomainBreaker
from fast_parser.rss.client import open_client, request_timeout
from fast_parser.rss.collector import host_locks
from fast_parser.rss.extract import PageExtractor, TextExtractor, looks_like_antibot
from fast_parser.rss.fetch import RETRY_STATUSES, fetch_with_retries, format_error
from fast_parser.textutil import content_hash, normalize_ws
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)

_HOSTILE = RETRY_STATUSES

# Attempt 1 → 15 min, 2 → 1 h, 3 → 6 h, 4+ → 24 h (capped by max attempts).
DEFAULT_RETRY_SCHEDULE = (15 * 60, 60 * 60, 6 * 60 * 60, 24 * 60 * 60, 24 * 60 * 60)


@dataclass
class FulltextReport:
    checked: int = 0
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    remaining: int = 0
    breaker_domains: int = 0
    opened: list[str] = field(default_factory=list)
    reprocessed: int = 0


class _Breaker:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.failures: dict[str, int] = {}
        self.open_until: dict[str, datetime] = {}
        self.errors: dict[str, str] = {}
        self.opened_now: list[str] = []
        self._lock = asyncio.Lock()

    def load(self, session: Session, now: datetime) -> None:
        for row in session.scalars(select(DomainBreaker)):
            self.failures[row.domain] = row.failures or 0
            if row.last_error:
                self.errors[row.domain] = row.last_error
            if row.open_until is not None and row.open_until > now:
                self.open_until[row.domain] = row.open_until

    def save(self, session: Session, now: datetime) -> None:
        domains = set(self.failures) | set(self.open_until)
        for domain in domains:
            row = session.get(DomainBreaker, domain)
            if row is None:
                row = DomainBreaker(domain=domain, failures=0, updated_at=now)
                session.add(row)
            row.failures = self.failures.get(domain, 0)
            row.open_until = self.open_until.get(domain)
            row.last_error = self.errors.get(domain)
            row.updated_at = now

    async def allow(self, host: str, now: datetime) -> bool:
        async with self._lock:
            until = self.open_until.get(host)
            return until is None or until <= now

    async def success(self, host: str) -> None:
        async with self._lock:
            self.failures[host] = 0
            self.open_until.pop(host, None)

    async def failure(self, host: str, error: str, now: datetime) -> bool:
        """Return True when this failure opens or extends the pause."""
        async with self._lock:
            count = self.failures.get(host, 0) + 1
            self.failures[host] = count
            self.errors[host] = error[:500]
            if count < self.settings.collector.breaker_failures:
                return False
            power = count - self.settings.collector.breaker_failures
            pause = min(
                self.settings.collector.breaker_pause_seconds * (2**power),
                self.settings.collector.breaker_pause_cap_seconds,
            )
            self.open_until[host] = now + timedelta(seconds=pause)
            if host not in self.opened_now:
                self.opened_now.append(host)
            return True


def run_fulltext(
    settings: AppSettings,
    *,
    retry_failed: bool = False,
    since=None,
    source_id: str | None = None,
    limit: int | None = None,
    article_ids: list[int] | None = None,
) -> FulltextReport:
    session = _open(settings)
    try:
        if retry_failed or article_ids:
            _force_retry(
                session,
                settings,
                since=since,
                source_id=source_id,
                limit=limit,
                article_ids=article_ids,
                include_failed=bool(retry_failed or article_ids),
            )
            session.commit()
        return asyncio.run(
            drain_fulltext(
                settings,
                session,
                since=since,
                source_id=source_id,
                limit=limit,
                article_ids=article_ids,
            )
        )
    finally:
        session.close()


def _open(settings: AppSettings):
    from fast_parser.service import open_session

    return open_session(settings)


def _force_retry(
    session: Session,
    settings: AppSettings,
    *,
    since=None,
    source_id: str | None,
    limit: int | None,
    article_ids: list[int] | None,
    include_failed: bool,
) -> int:
    """Reset next_at so due-queue picks articles now. Does not touch ok fulltext."""
    now = utcnow()
    stmt = select(Article).where(Article.fulltext_status.in_(("pending", "failed")))
    if article_ids:
        stmt = stmt.where(Article.id.in_(article_ids))
    else:
        if not include_failed:
            stmt = stmt.where(Article.fulltext_status == "pending")
        if source_id:
            stmt = stmt.where(Article.source_id == source_id)
        if since is not None:
            stmt = stmt.where(
                or_(Article.published_at >= since, Article.fetched_at >= since)
            )
        # Prefer short / rss bodies that still need a page.
        min_chars = settings.collector.fulltext_min_chars
        stmt = stmt.where(
            or_(
                Article.content_origin == "rss",
                Article.text_length.is_(None),
                Article.text_length < min_chars,
                Article.fulltext_status == "failed",
            )
        )
    if limit is not None:
        stmt = stmt.limit(max(limit, 1))
    rows = list(session.scalars(stmt))
    for article in rows:
        if article.fulltext_status == "ok":
            continue
        article.fulltext_next_at = now
        if article.fulltext_status == "failed" and include_failed:
            # Allow another wave without wiping history.
            article.fulltext_status = "pending"
    return len(rows)


async def drain_fulltext(
    settings: AppSettings,
    session: Session,
    *,
    client: httpx.AsyncClient | None = None,
    extractor: TextExtractor | None = None,
    since=None,
    source_id: str | None = None,
    limit: int | None = None,
    article_ids: list[int] | None = None,
) -> FulltextReport:
    report = FulltextReport()
    now = utcnow()
    breaker = _Breaker(settings)
    breaker.load(session, now)
    extractor = extractor or PageExtractor()
    semaphore = asyncio.Semaphore(max(settings.http.fulltext_concurrency, 1))
    locks = host_locks(settings.http.per_host_concurrency, settings.collector.host_concurrency)
    owns_client = client is None
    http = client or open_client(settings)
    batch_limit = settings.collector.fulltext_batch
    if limit is not None:
        batch_limit = min(batch_limit, max(limit, 1))
    tried = 0
    try:
        while True:
            now = utcnow()
            remaining_budget = None if limit is None else max(limit - tried, 0)
            if remaining_budget == 0:
                break
            take = batch_limit if remaining_budget is None else min(batch_limit, remaining_budget)
            rows = list(
                session.scalars(
                    _due(
                        now,
                        take,
                        since=since,
                        source_id=source_id,
                        article_ids=article_ids,
                    )
                )
            )
            if not rows:
                break
            jobs = await asyncio.gather(
                *(_fetch_one(http, settings, extractor, breaker, semaphore, locks, row) for row in rows)
            )
            reprocessed = _apply(session, settings, breaker, jobs)
            breaker.save(session, utcnow())
            session.commit()
            for host in breaker.opened_now:
                if host not in report.opened:
                    report.opened.append(host)
                    log.warning("домен %s на паузе, ссылки остаются в очереди полного текста", host)
            report.checked += sum(1 for job in jobs if job.kind != "skipped")
            report.ok += sum(1 for job in jobs if job.kind == "ok")
            report.failed += sum(1 for job in jobs if job.kind == "failed")
            report.skipped += sum(1 for job in jobs if job.kind == "skipped")
            report.reprocessed += reprocessed
            tried += len(jobs)
            log.info(
                "полный текст: ок %s, ошибки %s, пропущено %s, доменов на паузе %s",
                report.ok,
                report.failed,
                report.skipped,
                len(breaker.open_until),
            )
            if jobs and all(job.kind == "skipped" for job in jobs):
                break
            if limit is not None and tried >= limit:
                break
        report.remaining = _remaining(session)
        report.breaker_domains = sum(1 for moment in breaker.open_until.values() if moment > utcnow())
        log.info(
            "полный текст закончен: ок %s, ошибки %s, в очереди %s, доменов на паузе %s",
            report.ok,
            report.failed,
            report.remaining,
            report.breaker_domains,
        )
        return report
    finally:
        if owns_client:
            await http.aclose()


@dataclass
class _Job:
    article_id: int
    kind: str
    text: str = ""
    error: str = ""
    host: str = ""
    soft: bool = False


def _due(
    now: datetime,
    limit: int,
    *,
    since=None,
    source_id: str | None = None,
    article_ids: list[int] | None = None,
):
    stmt = (
        select(Article)
        .where(Article.fulltext_status.in_(("pending", "failed")))
        .where(or_(Article.fulltext_next_at.is_(None), Article.fulltext_next_at <= now))
        .order_by(Article.published_at.is_(None), Article.published_at.desc(), Article.id.desc())
        .limit(max(limit, 1))
    )
    if article_ids:
        stmt = stmt.where(Article.id.in_(article_ids))
    if source_id:
        stmt = stmt.where(Article.source_id == source_id)
    if since is not None:
        stmt = stmt.where(or_(Article.published_at >= since, Article.fetched_at >= since))
    return stmt


def _remaining(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Article)
            .where(Article.fulltext_status.in_(("pending", "failed")))
        )
        or 0
    )


async def _fetch_one(
    client: httpx.AsyncClient,
    settings: AppSettings,
    extractor: TextExtractor,
    breaker: _Breaker,
    semaphore: asyncio.Semaphore,
    locks: dict[str, asyncio.Semaphore],
    article: Article,
) -> _Job:
    # Already have a full body — never re-fetch.
    if article.fulltext_status == "ok" and len(article.text or "") >= settings.collector.fulltext_min_chars:
        return _Job(article.id, "skipped", host="", soft=True)
    host = (urlsplit(article.canonical_url).hostname or "").removeprefix("www.").lower()
    if not host or not article.canonical_url.startswith(("http://", "https://")):
        return _Job(article.id, "failed", error="нет адреса страницы", host=host)
    async with semaphore:
        async with locks[host]:
            if not await breaker.allow(host, utcnow()):
                return _Job(article.id, "skipped", host=host)
            try:
                response = await fetch_with_retries(
                    client,
                    article.canonical_url,
                    headers={
                        "User-Agent": settings.http.user_agent,
                        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": settings.http.accept_language,
                    },
                    timeout=request_timeout(settings, read=settings.http.fulltext_read_timeout_seconds),
                    retries=settings.http.fulltext_retries,
                    backoff_seconds=settings.http.backoff_seconds,
                    backoff_multiplier=settings.http.backoff_multiplier,
                )
            except Exception as exc:
                message = format_error(exc)
                if await breaker.failure(host, message, utcnow()):
                    log.warning("домен %s не отвечает: %s", host, message)
                return _Job(article.id, "failed", error=message, host=host)
            if response.status_code in _HOSTILE:
                message = f"HTTP {response.status_code}"
                if await breaker.failure(host, message, utcnow()):
                    log.warning("домен %s не отвечает: %s", host, message)
                return _Job(article.id, "failed", error=message, host=host)
            await breaker.success(host)
            status_code = response.status_code
            payload = response.content
            page_url = str(response.url)
            page_text = response.text
            if status_code >= 400 or len(payload) > settings.collector.max_article_bytes:
                reason = "ответ слишком большой" if status_code < 400 else f"HTTP {status_code}"
                return _Job(article.id, "failed", error=reason, host=host, soft=status_code not in _HOSTILE)
    if looks_like_antibot(page_text):
        return _Job(
            article.id,
            "failed",
            error="антибот/challenge на странице (нужен повтор позже или российский IP)",
            host=host,
            soft=True,
        )
    try:
        extracted = extractor.extract(page_text, page_url)
    except Exception as exc:
        return _Job(article.id, "failed", error=format_error(exc), host=host, soft=True)
    cleaned = normalize_ws(extracted or "")
    current = article.text or ""
    if cleaned and len(cleaned) > len(current):
        return _Job(article.id, "ok", text=cleaned, host=host)
    return _Job(article.id, "failed", error="на странице нет более длинного текста", host=host, soft=True)


def _apply(session: Session, settings: AppSettings, breaker: _Breaker, jobs: list[_Job]) -> int:
    now = utcnow()
    ok_ids: list[int] = []
    for job in jobs:
        article = session.scalar(select(Article).where(Article.id == job.article_id))
        if article is None:
            continue
        if job.kind == "skipped":
            until = breaker.open_until.get(job.host)
            if until is not None and (article.fulltext_next_at is None or article.fulltext_next_at < until):
                article.fulltext_next_at = until
            continue
        if job.kind == "ok":
            _store(session, article, job.text, now)
            ok_ids.append(article.id)
            continue
        _postpone(article, job.error, settings, now)
    session.flush()
    reprocessed = 0
    for article_id in ok_ids:
        if _reprocess_one(session, settings, article_id):
            reprocessed += 1
    return reprocessed


def _store(session: Session, article: Article, text: str, now: datetime) -> None:
    changed = text != (article.text or "")
    article.text = text
    article.text_length = len(text)
    article.content_origin = "extracted"
    article.fulltext_status = "ok"
    article.fulltext_error = None
    article.fulltext_next_at = None
    article.updated_at = now
    digest = content_hash(article.title, text, article.canonical_url)
    clash = session.scalar(
        select(Article.id).where(
            Article.source_id == article.source_id,
            Article.content_hash == digest,
            Article.id != article.id,
        )
    )
    if clash is None:
        article.content_hash = digest
    if changed:
        article.category = None
        article.category_confidence = None
        article.category_id = None
        article.sentiment = None
        article.sentiment_score = None
        article.fake_score = None
        article.fake_label = None
        article.event_id = None
        article.pipeline_status = "pending"


def _postpone(article: Article, error: str, settings: AppSettings, now: datetime) -> None:
    article.fulltext_attempts = (article.fulltext_attempts or 0) + 1
    article.fulltext_error = (error or "не удалось")[:500]
    article.updated_at = now
    max_attempts = max(1, settings.collector.fulltext_max_attempts)
    if article.fulltext_attempts >= max_attempts:
        article.fulltext_status = "failed"
        article.fulltext_next_at = now + timedelta(days=365)
        return
    delay = _retry_delay(article.fulltext_attempts, settings)
    article.fulltext_next_at = now + timedelta(seconds=delay)
    article.fulltext_status = "pending"


def _retry_delay(attempt: int, settings: AppSettings) -> float:
    schedule = list(getattr(settings.collector, "fulltext_retry_schedule", None) or DEFAULT_RETRY_SCHEDULE)
    if not schedule:
        schedule = list(DEFAULT_RETRY_SCHEDULE)
    index = max(0, min(attempt - 1, len(schedule) - 1))
    delay = float(schedule[index])
    # Honour legacy single-base setting as a floor when schedule is default-sized.
    base = float(settings.collector.fulltext_retry_seconds or 0)
    if base > 0 and delay < base and attempt == 1:
        delay = base
    cap = float(settings.collector.fulltext_retry_cap_seconds or 24 * 60 * 60)
    return min(delay, cap)


def _reprocess_one(session: Session, settings: AppSettings, article_id: int) -> bool:
    """Category / sentiment / risk / event for one article after a successful extract."""
    article = session.get(Article, article_id)
    if article is None or article.fulltext_status != "ok":
        return False
    try:
        from fast_parser.pipeline.runner import Pipeline
        from fast_parser.pipeline.stubs import build_processors

        pipeline = Pipeline(build_processors(settings.pipeline.processors, settings))
        pipeline.apply(article)
        session.flush()
    except Exception:
        log.exception("не удалось разметить статью %s после догрузки текста", article_id)
    try:
        from fast_parser.credibility import refresh_risk, weights_from_settings

        refresh_risk(session, weights=weights_from_settings(settings), article_ids=[article_id])
    except Exception:
        log.exception("риск для статьи %s", article_id)
    try:
        from fast_parser.cluster import run_clustering, settings_from_app

        cfg = settings_from_app(settings)
        if cfg.enabled:
            run_clustering(session, cfg=cfg, only_missing=True)
    except Exception:
        log.exception("кластеризация после статьи %s", article_id)
    return True


def fulltext_gaps_by_source(session: Session, *, min_chars: int = 500) -> list[dict]:
    """Counts of articles still without a usable full body, grouped by source."""
    from fast_parser.models import Source

    stmt = (
        select(
            Article.source_id,
            Source.name,
            func.count(),
        )
        .join(Source, Source.id == Article.source_id)
        .where(
            or_(
                Article.fulltext_status.in_(("pending", "failed")),
                Article.content_origin == "rss",
            )
        )
        .where(or_(Article.text_length.is_(None), Article.text_length < min_chars))
        .group_by(Article.source_id, Source.name)
        .order_by(func.count().desc())
    )
    rows = []
    for source_id, name, count in session.execute(stmt):
        rows.append({"source_id": source_id, "name": name, "count": int(count)})
    return rows
