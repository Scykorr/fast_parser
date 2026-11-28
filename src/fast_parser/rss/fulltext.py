"""Queue that fills in article pages after the feed itself has already been stored.

A domain that keeps failing is paused. Its links stay pending and are tried again
on a later `fast-parser fulltext` or the next `run`.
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
from fast_parser.rss.extract import PageExtractor, TextExtractor
from fast_parser.rss.fetch import RETRY_STATUSES, fetch_with_retries, format_error
from fast_parser.textutil import content_hash, normalize_ws
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)

_HOSTILE = RETRY_STATUSES


@dataclass
class FulltextReport:
    checked: int = 0
    ok: int = 0
    failed: int = 0
    skipped: int = 0
    remaining: int = 0
    breaker_domains: int = 0
    opened: list[str] = field(default_factory=list)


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


def run_fulltext(settings: AppSettings) -> FulltextReport:
    session = _open(settings)
    try:
        return asyncio.run(drain_fulltext(settings, session))
    finally:
        session.close()


def _open(settings: AppSettings):
    from fast_parser.service import open_session

    return open_session(settings)


async def drain_fulltext(
    settings: AppSettings,
    session: Session,
    *,
    client: httpx.AsyncClient | None = None,
    extractor: TextExtractor | None = None,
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
    try:
        while True:
            now = utcnow()
            rows = list(session.scalars(_due(now, settings.collector.fulltext_batch)))
            if not rows:
                break
            jobs = await asyncio.gather(
                *(_fetch_one(http, settings, extractor, breaker, semaphore, locks, row) for row in rows)
            )
            _apply(session, settings, breaker, jobs)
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
            log.info(
                "полный текст: ок %s, ошибки %s, пропущено %s, домены на паузе %s",
                report.ok,
                report.failed,
                report.skipped,
                len(breaker.open_until),
            )
            if jobs and all(job.kind == "skipped" for job in jobs):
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


def _due(now: datetime, limit: int):
    return (
        select(Article)
        .where(Article.fulltext_status.in_(("pending", "failed")))
        .where(or_(Article.fulltext_next_at.is_(None), Article.fulltext_next_at <= now))
        .order_by(Article.published_at.is_(None), Article.published_at.desc(), Article.id.desc())
        .limit(max(limit, 1))
    )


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
    try:
        extracted = extractor.extract(page_text, page_url)
    except Exception as exc:
        return _Job(article.id, "failed", error=format_error(exc), host=host, soft=True)
    cleaned = normalize_ws(extracted or "")
    if cleaned and len(cleaned) > len(article.text or ""):
        return _Job(article.id, "ok", text=cleaned, host=host)
    return _Job(article.id, "failed", error="на странице нет более длинного текста", host=host, soft=True)


def _apply(session: Session, settings: AppSettings, breaker: _Breaker, jobs: list[_Job]) -> None:
    now = utcnow()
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
            continue
        _postpone(article, job.error, settings, now, soft=job.soft)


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
        article.pipeline_status = "pending"


def _postpone(article: Article, error: str, settings: AppSettings, now: datetime, *, soft: bool) -> None:
    article.fulltext_attempts = (article.fulltext_attempts or 0) + 1
    article.fulltext_error = (error or "не удалось")[:500]
    article.updated_at = now
    # A page that answered but has no article body will not improve in this run.
    # Timeouts and 5xx stay on a short backoff and can open the domain pause.
    if soft:
        article.fulltext_status = "failed"
        article.fulltext_next_at = now + timedelta(seconds=settings.collector.fulltext_retry_cap_seconds)
        return
    power = max(article.fulltext_attempts - 1, 0)
    delay = min(
        settings.collector.fulltext_retry_seconds * (settings.http.backoff_multiplier**power),
        settings.collector.fulltext_retry_cap_seconds,
    )
    article.fulltext_next_at = now + timedelta(seconds=delay)
    article.fulltext_status = (
        "failed" if article.fulltext_attempts >= settings.collector.fulltext_max_attempts else "pending"
    )
