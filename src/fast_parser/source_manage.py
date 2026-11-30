"""Add / edit / enable / disable / remove sources with DB overrides."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from fast_parser.catalog import (
    FEDERAL_SUBJECT_CODES,
    HtmlSite,
    RssFeed,
    SourceSpec,
    TelegramChannel,
    VkCommunity,
    load_catalog,
)
from fast_parser.config import AppSettings
from fast_parser.models import Article, Feed, Source, SourceOverride
from fast_parser.source_detect import DetectedSource, detect_url
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)


@dataclass
class ManageResult:
    source_id: str
    action: str
    warning: str | None = None


def preview_source(url: str, settings: AppSettings) -> DetectedSource:
    return detect_url(url, settings)


def add_source(
    session: Session,
    settings: AppSettings,
    *,
    url: str,
    name: str | None = None,
    source_type: str | None = None,
    role: str | None = None,
    region: str | None = None,
    region_code: str | None = None,
    federal_district: str | None = None,
    source_id: str | None = None,
    enable: bool = True,
    detected: DetectedSource | None = None,
) -> ManageResult:
    detected = detected or detect_url(url, settings)
    sid = _safe_id(source_id or detected.suggested_id)
    if session.get(Source, sid) is not None:
        raise ValueError(f"Источник {sid} уже есть")
    now = utcnow()
    row = Source(
        id=sid,
        name=name or detected.suggested_name,
        type=source_type or detected.suggested_type,
        role=role or detected.suggested_role,
        site=detected.site,
        status="ok" if enable else "disabled",
        region=region or detected.region,
        region_code=region_code or detected.region_code,
        federal_district=federal_district or detected.federal_district,
        managed_by="user",
        updated_at=now,
    )
    if detected.kind == "telegram":
        row.telegram_username = detected.telegram_username
        row.telegram_title = name or detected.suggested_name
        row.telegram_check = "ok" if enable else "disabled"
    elif detected.kind == "vk":
        row.vk_screen_name = detected.vk_screen_name
        row.vk_title = name or detected.suggested_name
        row.vk_check = "ok" if enable else "disabled"
    elif detected.kind == "rss":
        feed = Feed(
            source_id=sid,
            url=detected.feed_url or detected.url,
            title=name or detected.suggested_name,
            check_status="ok",
            enabled=enable,
        )
        session.add(feed)
    else:
        row.html_list_url = detected.html_list_url or detected.url
        row.html_check = "ok" if enable else "disabled"
        row.html_meta = {"kind": "html"}
    session.add(row)
    session.add(
        SourceOverride(
            source_id=sid,
            origin="user",
            enabled=enable,
            deleted=False,
            name=row.name,
            type=row.type,
            role=row.role,
            region=row.region,
            region_code=row.region_code,
            federal_district=row.federal_district,
            updated_at=now,
        )
    )
    session.commit()
    warning = _region_media_warning(session, row.region_code)
    _append_user_yaml(settings, row, detected)
    return ManageResult(source_id=sid, action="added", warning=warning)


def set_enabled(session: Session, source_id: str, enabled: bool, *, reason: str | None = None) -> ManageResult:
    row = session.get(Source, source_id)
    if row is None:
        raise ValueError(f"Источник {source_id} не найден")
    now = utcnow()
    override = session.get(SourceOverride, source_id) or SourceOverride(
        source_id=source_id, origin=row.managed_by or "catalog", updated_at=now
    )
    override.enabled = enabled
    override.deleted = False
    override.disabled_reason = None if enabled else (reason or "выключено вручную")
    override.updated_at = now
    session.merge(override)
    row.status = "ok" if enabled else "disabled"
    for feed in session.scalars(select(Feed).where(Feed.source_id == source_id)):
        if enabled:
            if feed.check_status in {"ok", "blocked_from_box_verified", None}:
                feed.enabled = True
        else:
            feed.enabled = False
    if row.html_list_url:
        row.html_check = "ok" if enabled else "disabled"
    if row.telegram_username:
        row.telegram_check = "ok" if enabled else "disabled"
    if row.vk_screen_name:
        row.vk_check = "ok" if enabled else "disabled"
    row.updated_at = now
    session.commit()
    warning = None if enabled else _region_media_warning(session, row.region_code)
    return ManageResult(source_id=source_id, action="enabled" if enabled else "disabled", warning=warning)


def edit_source(
    session: Session,
    source_id: str,
    *,
    name: str | None = None,
    source_type: str | None = None,
    role: str | None = None,
    region: str | None = None,
    region_code: str | None = None,
    federal_district: str | None = None,
    notes: str | None = None,
) -> ManageResult:
    row = session.get(Source, source_id)
    if row is None:
        raise ValueError(f"Источник {source_id} не найден")
    now = utcnow()
    override = session.get(SourceOverride, source_id) or SourceOverride(
        source_id=source_id, origin=row.managed_by or "catalog", updated_at=now
    )
    if name is not None:
        row.name = name
        override.name = name
    if source_type is not None:
        row.type = source_type
        override.type = source_type
    if role is not None:
        row.role = role
        override.role = role
    if region is not None:
        row.region = region
        override.region = region
    if region_code is not None:
        row.region_code = region_code
        override.region_code = region_code
    if federal_district is not None:
        row.federal_district = federal_district
        override.federal_district = federal_district
    if notes is not None:
        row.notes = notes
        override.notes = notes
    override.updated_at = now
    row.updated_at = now
    session.merge(override)
    session.commit()
    return ManageResult(source_id=source_id, action="edited")


def remove_source(
    session: Session,
    source_id: str,
    *,
    delete_articles: bool = False,
) -> ManageResult:
    row = session.get(Source, source_id)
    if row is None:
        raise ValueError(f"Источник {source_id} не найден")
    region_code = row.region_code
    now = utcnow()
    override = session.get(SourceOverride, source_id) or SourceOverride(
        source_id=source_id, origin=row.managed_by or "catalog", updated_at=now
    )
    override.deleted = True
    override.enabled = False
    override.delete_articles = delete_articles
    override.updated_at = now
    session.merge(override)
    if delete_articles:
        session.execute(delete(Article).where(Article.source_id == source_id))
    for feed in session.scalars(select(Feed).where(Feed.source_id == source_id)):
        feed.enabled = False
    row.status = "disabled"
    row.updated_at = now
    session.commit()
    warning = _region_media_warning(session, region_code)
    return ManageResult(source_id=source_id, action="removed", warning=warning)


def health_report(session: Session) -> list[dict]:
    rows = []
    for source in session.scalars(select(Source).order_by(Source.id)):
        feeds = list(session.scalars(select(Feed).where(Feed.source_id == source.id)))
        enabled_feeds = sum(1 for f in feeds if f.enabled)
        dead = []
        for feed in feeds:
            if feed.enabled and feed.check_status not in {"ok", "blocked_from_box_verified", None}:
                dead.append(feed.url)
        rows.append(
            {
                "id": source.id,
                "name": source.name,
                "status": source.status,
                "region_code": source.region_code,
                "feeds": len(feeds),
                "feeds_enabled": enabled_feeds,
                "telegram": source.telegram_check,
                "vk": source.vk_check,
                "html": source.html_check,
                "dead_feeds": dead,
                "ok": source.status != "disabled"
                and (
                    enabled_feeds > 0
                    or source.telegram_check == "ok"
                    or source.vk_check == "ok"
                    or source.html_check == "ok"
                ),
            }
        )
    return rows


def auto_disable_dead(session: Session, *, consecutive_failures: int = 5) -> list[str]:
    """Disable sources whose enabled feeds all look dead."""
    from fast_parser.models import FeedState

    disabled: list[str] = []
    for source in session.scalars(select(Source).where(Source.status != "disabled")):
        feeds = list(session.scalars(select(Feed).where(Feed.source_id == source.id, Feed.enabled.is_(True))))
        if not feeds:
            continue
        all_dead = True
        for feed in feeds:
            state = session.get(FeedState, feed.id)
            if state is None or (state.consecutive_failures or 0) < consecutive_failures:
                all_dead = False
                break
        if all_dead:
            set_enabled(session, source.id, False, reason=f"авто: {consecutive_failures}+ ошибок лент подряд")
            disabled.append(source.id)
    return disabled


def discover_candidates(
    settings: AppSettings,
    *,
    region_code: str | None = None,
    limit: int = 20,
) -> list[DetectedSource]:
    """Semi-automatic: probe official portal /news paths from existing catalog sites."""
    from fast_parser.catalog import load_merged_catalog

    paths = [settings.sources_path]
    for attr in ("regional_sources_path", "vk_sources_path", "tg_public_sources_path", "extra_sources_path"):
        path = getattr(settings, attr, None)
        if path is not None:
            paths.append(path)
    catalog = load_merged_catalog([p for p in paths if p is not None and Path(p).exists()])
    candidates: list[DetectedSource] = []
    seen_hosts: set[str] = set()
    for spec in catalog.sources:
        if region_code and spec.region_code != region_code:
            continue
        if not spec.site:
            continue
        host = re.sub(r"^https?://(www\.)?", "", spec.site).split("/")[0].lower()
        if host in seen_hosts:
            continue
        seen_hosts.add(host)
        if spec.rss:
            continue
        for suffix in ("/news/", "/novosti/", "/press/", "/rss", "/feed"):
            url = spec.site.rstrip("/") + suffix
            try:
                detected = detect_url(url, settings)
            except Exception:
                continue
            if detected.kind in {"rss", "html"} and detected.preview:
                detected.region = spec.region
                detected.region_code = spec.region_code
                detected.federal_district = spec.federal_district
                detected.suggested_type = "сайт" if detected.kind == "html" else detected.suggested_type
                candidates.append(detected)
                break
        if len(candidates) >= limit:
            break
    return candidates


def coverage_stats(session: Session) -> dict:
    from collections import Counter

    by_code: Counter[str] = Counter()
    media_by_code: Counter[str] = Counter()
    total = 0
    for source in session.scalars(select(Source).where(Source.status != "disabled")):
        total += 1
        if source.region_code:
            by_code[source.region_code] += 1
            if (source.role or "media") == "media":
                media_by_code[source.region_code] += 1
    covered = [by_code.get(code, 0) for code in sorted(FEDERAL_SUBJECT_CODES)]
    media_counts = [media_by_code.get(code, 0) for code in sorted(FEDERAL_SUBJECT_CODES)]
    return {
        "sources_total": total,
        "subjects": len(FEDERAL_SUBJECT_CODES),
        "subjects_with_source": sum(1 for n in covered if n > 0),
        "subjects_with_media": sum(1 for n in media_counts if n > 0),
        "min_per_region": min(covered) if covered else 0,
        "avg_per_region": round(sum(covered) / len(covered), 2) if covered else 0,
        "max_per_region": max(covered) if covered else 0,
        "min_media_per_region": min(media_counts) if media_counts else 0,
        "regions_without_media": [c for c in sorted(FEDERAL_SUBJECT_CODES) if media_by_code.get(c, 0) == 0],
    }


def _region_media_warning(session: Session, region_code: str | None) -> str | None:
    if not region_code:
        return None
    media = session.scalar(
        select(func.count())
        .select_from(Source)
        .where(
            Source.region_code == region_code,
            Source.status != "disabled",
            Source.role == "media",
        )
    )
    if media == 0:
        return f"В регионе {region_code} не осталось включённых СМИ"
    return None


def _safe_id(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", (raw or "").lower()).strip("_")
    return (slug or "source")[:64]


def _append_user_yaml(settings: AppSettings, row: Source, detected: DetectedSource) -> None:
    """Persist user-added source into config/sources_user.yaml when possible."""
    path = getattr(settings, "user_sources_path", None)
    if path is None:
        root = Path(settings.config_path).resolve().parent if settings.config_path else Path("config")
        path = root / "sources_user.yaml"
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            catalog = load_catalog(path)
            sources = list(catalog.sources)
        else:
            sources = []
        if any(s.id == row.id for s in sources):
            return
        spec = SourceSpec(
            id=row.id,
            name=row.name,
            type=row.type,
            site=row.site,
            status=row.status,
            region=row.region,
            region_code=row.region_code,
            federal_district=row.federal_district,
            role=row.role,
            notes=row.notes,
        )
        if detected.kind == "rss" and detected.feed_url:
            spec.rss = [RssFeed(url=detected.feed_url, check="ok", title=row.name)]
        elif detected.kind == "telegram" and detected.telegram_username:
            spec.telegram = TelegramChannel(username=detected.telegram_username, check="ok", title=row.name)
        elif detected.kind == "vk" and detected.vk_screen_name:
            spec.vk = VkCommunity(screen_name=detected.vk_screen_name, check="ok", title=row.name)
        else:
            spec.html = HtmlSite(list_url=detected.html_list_url or detected.url, check="ok")
        sources.append(spec)
        payload = {
            "generated_at": utcnow().isoformat(),
            "verification_agent": "user-add",
            "sources": [s.model_dump(exclude_none=True) for s in sources],
        }
        import yaml

        path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    except Exception:
        log.exception("не удалось записать %s", path)
