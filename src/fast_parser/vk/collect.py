"""Catch up VK communities from the catalog."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.config import AppSettings
from fast_parser.models import Article, Source, VkCursor
from fast_parser.pipeline.runner import Pipeline
from fast_parser.storage import upsert_article
from fast_parser.timeutil import utcnow
from fast_parser.urls import canonical_url
from fast_parser.vk.credentials import service_token
from fast_parser.vk.posts import acceptable, to_item


@dataclass
class VkStats:
    communities: int = 0
    ok: int = 0
    error: int = 0
    fetched: int = 0
    new: int = 0
    skipped: int = 0
    duplicate: int = 0
    mode: str = "off"
    errors: list[tuple[str, str]] = field(default_factory=list)


def collect_vk(
    settings: AppSettings,
    session: Session,
    *,
    pipeline: Pipeline | None = None,
    pause_seconds: float | None = None,
    since=None,
    web_only: bool = False,
) -> VkStats:
    if not settings.vk.enabled:
        return VkStats(mode="off")
    communities = [
        source
        for source in session.scalars(select(Source).order_by(Source.id))
        if (source.vk_screen_name or source.vk_group_id) and (source.vk_check or "") == "ok"
    ]
    stats = VkStats(communities=len(communities))
    use_api = (not web_only) and bool(getattr(settings.vk, "use_api", False))
    token = service_token(token_file=settings.vk.token_file) if use_api else None
    stats.mode = "api" if token else "web"
    pause = settings.vk.pause_seconds if pause_seconds is None else pause_seconds
    for index, source in enumerate(communities):
        if index and pause > 0:
            time.sleep(pause)
        try:
            _one(
                settings,
                session,
                source,
                stats,
                token=token,
                pipeline=pipeline,
                since=since,
            )
            stats.ok += 1
        except Exception as exc:
            stats.error += 1
            label = source.vk_screen_name or (f"club{source.vk_group_id}" if source.vk_group_id else source.id)
            stats.errors.append((label, str(exc)))
            session.rollback()
    return stats


def _one(settings, session, source, stats, *, token, pipeline, since=None) -> None:
    cursor = session.get(VkCursor, source.id)
    last_id = cursor.last_post_id if cursor else 0
    limit = settings.vk.catchup_limit if last_id else settings.vk.first_run_limit
    posts = _fetch(source, last_id=last_id, limit=limit, token=token)
    highest = last_id
    owner_seen = cursor.owner_id if cursor else None
    for post in posts:
        highest = max(highest, post.post_id)
        owner_seen = post.owner_id
        stats.fetched += 1
        if post.post_id <= last_id:
            continue
        published = post.published_at
        if since is not None and published is not None and published < since:
            stats.skipped += 1
            continue
        if not acceptable(post.text):
            stats.skipped += 1
            continue
        if _linked_article(session, post.links or []):
            stats.duplicate += 1
            continue
        item = to_item(
            owner_id=post.owner_id,
            post_id=post.post_id,
            text=post.text,
            published_at=post.published_at,
            screen_name=source.vk_screen_name,
            likes=post.likes,
            views=post.views,
            links=post.links,
        )
        result = upsert_article(session, source_id=source.id, feed_id=None, item=item, language="ru")
        if result.action == "new":
            stats.new += 1
            if result.article is not None:
                result.article.fulltext_status = "ok"
        else:
            stats.duplicate += 1
    screen = source.vk_screen_name or ""
    if cursor is None:
        cursor = VkCursor(
            source_id=source.id,
            screen_name=screen,
            owner_id=owner_seen,
            last_post_id=highest,
            updated_at=utcnow(),
        )
        session.add(cursor)
    else:
        cursor.last_post_id = highest
        cursor.screen_name = screen or cursor.screen_name
        if owner_seen is not None:
            cursor.owner_id = owner_seen
        cursor.updated_at = utcnow()
    session.commit()


def _fetch(source: Source, *, last_id: int, limit: int, token: str | None):
    from fast_parser.vk.api import wall_get
    from fast_parser.vk.web import fetch_public_wall

    owner_id = -abs(int(source.vk_group_id)) if source.vk_group_id else None
    domain = source.vk_screen_name
    if token:
        posts = wall_get(token=token, owner_id=owner_id, domain=domain if owner_id is None else None, count=limit)
        return [post for post in posts if post.post_id > last_id][-limit:]
    wall = fetch_public_wall(screen_name=domain, group_id=source.vk_group_id)
    if not wall.alive:
        raise RuntimeError(
            "публичная веб-версия не отдала посты "
            "(m.vk.com с этой машины часто только SPA; нужен group_id для виджета или VK_SERVICE_TOKEN)"
        )
    return [post for post in wall.posts if post.post_id > last_id][-limit:]


def _linked_article(session: Session, links: list[str]) -> bool:
    for link in links:
        if "vk.com/" in link or "vk.ru/" in link:
            continue
        found = session.scalar(select(Article.id).where(Article.canonical_url == canonical_url(link)))
        if found is not None:
            return True
    return False
