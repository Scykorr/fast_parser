from __future__ import annotations

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from fast_parser.catalog import FEDERAL_SUBJECT_CODES
from fast_parser.models import Article, Feed, FeedState, Source
from fast_parser.search_filters import ArticleFilters, apply_article_filters


def search_articles(session: Session, filters: ArticleFilters) -> tuple[list[tuple[Article, Source]], int]:
    stmt = select(Article, Source).join(Source, Article.source_id == Source.id)
    stmt = apply_article_filters(session, stmt, filters)
    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if (filters.sort or "") == "risk":
        order = (
            func.coalesce(Article.fake_score, -1.0).desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
    else:
        order = (Article.published_at.desc(), Article.id.desc())
    rows = session.execute(stmt.order_by(*order).limit(filters.limit).offset(filters.offset)).all()
    return [(row[0], row[1]) for row in rows], int(total)


def suspicious_articles(session: Session, *, limit: int = 50) -> list[tuple[Article, Source]]:
    """Top marked stories for the dedicated review page."""
    stmt = (
        select(Article, Source)
        .join(Source, Article.source_id == Source.id)
        .where(Article.fake_label.in_(("possible", "review")))
        .order_by(func.coalesce(Article.fake_score, -1.0).desc(), Article.published_at.desc())
        .limit(limit)
    )
    return [(row[0], row[1]) for row in session.execute(stmt).all()]


def risk_level_counts(session: Session) -> dict[str, int]:
    rows = session.execute(
        select(Article.fake_label, func.count()).group_by(Article.fake_label)
    ).all()
    counts = {"possible": 0, "review": 0, "ok": 0, "total": 0}
    for label, count in rows:
        key = label or "ok"
        if key not in counts:
            key = "ok"
        counts[key] = int(count)
        counts["total"] += int(count)
    return counts


def snippets(session: Session, rows: list[tuple[Article, Source]], query: str | None) -> dict[int, str]:
    needle = (query or "").strip()
    if not needle or not rows:
        return {}
    if session.get_bind().dialect.name == "postgresql":
        found: dict[int, str] = {}
        for article, _source in rows:
            headline = session.execute(
                text(
                    """
                    SELECT ts_headline(
                        'russian',
                        coalesce(text, ''),
                        websearch_to_tsquery('russian', :q),
                        'StartSel=<mark>, StopSel=</mark>, MaxFragments=2, MaxWords=24'
                    )
                    FROM articles WHERE id = :id
                    """
                ),
                {"q": needle, "id": article.id},
            ).scalar()
            if headline:
                found[article.id] = headline
        return found
    found = {}
    folded = needle.casefold().strip('"')
    for article, _source in rows:
        haystack = f"{article.title}\n{article.text or ''}"
        at = haystack.casefold().find(folded.split()[0] if folded else "")
        if at < 0:
            continue
        start = max(0, at - 40)
        found[article.id] = haystack[start : start + 160]
    return found


def filter_choices(session: Session) -> dict:
    sources = session.execute(select(Source.id, Source.name).order_by(Source.name)).all()
    types = session.scalars(select(Source.type).distinct().order_by(Source.type)).all()
    regions = session.execute(
        select(Source.region_code, Source.region)
        .where(Source.region.is_not(None))
        .distinct()
        .order_by(Source.region)
    ).all()
    region_names = session.scalars(
        select(Source.region).where(Source.region.is_not(None)).distinct().order_by(Source.region)
    ).all()
    districts = session.scalars(
        select(Source.federal_district)
        .where(Source.federal_district.is_not(None))
        .distinct()
        .order_by(Source.federal_district)
    ).all()
    categories = session.scalars(
        select(Article.category).where(Article.category.is_not(None)).distinct().order_by(Article.category)
    ).all()
    roles = session.scalars(
        select(Source.role).where(Source.role.is_not(None)).distinct().order_by(Source.role)
    ).all()
    return {
        "sources": sources,
        "types": types,
        "regions": regions,
        "region_names": list(region_names),
        "districts": list(districts),
        "categories": list(categories),
        "roles": [item for item in roles if item in {"media", "authority", "public"}]
        or ["media", "authority", "public"],
        "sentiments": ["positive", "neutral", "negative"],
    }


def article_with_source(session: Session, article_id: int) -> tuple[Article, Source] | None:
    row = session.execute(
        select(Article, Source)
        .join(Source, Article.source_id == Source.id)
        .where(Article.id == article_id)
    ).first()
    if row is None:
        return None
    return row[0], row[1]


def source_statuses(session: Session) -> list[dict]:
    sources = list(session.scalars(select(Source).order_by(Source.name)))
    feeds = list(session.scalars(select(Feed).order_by(Feed.id)))
    states = {state.feed_id: state for state in session.scalars(select(FeedState))}
    grouped: dict[str, list[Feed]] = {}
    for feed in feeds:
        grouped.setdefault(feed.source_id, []).append(feed)
    payload = []
    for source in sources:
        feed_rows = []
        for feed in grouped.get(source.id, []):
            state = states.get(feed.id)
            feed_rows.append(
                {
                    "url": feed.url,
                    "title": feed.title,
                    "enabled": feed.enabled,
                    "check_status": feed.check_status,
                    "last_status": state.last_status if state else None,
                    "last_error": state.last_error if state else None,
                    "last_success_at": state.last_success_at if state else None,
                    "last_http_status": state.last_http_status if state else None,
                    "consecutive_failures": state.consecutive_failures if state else 0,
                }
            )
        payload.append({"source": source, "feeds": feed_rows})
    return payload


def region_coverage(session: Session) -> list[dict]:
    names = {
        code: (name, district)
        for code, name, district in session.execute(
            select(Source.region_code, Source.region, Source.federal_district)
            .where(Source.region_code.is_not(None))
            .distinct()
        )
    }
    source_counts = dict(
        session.execute(
            select(Source.region_code, func.count())
            .where(Source.region_code.is_not(None))
            .group_by(Source.region_code)
        ).all()
    )
    telegram_counts = dict(
        session.execute(
            select(Source.region_code, func.count())
            .where(Source.region_code.is_not(None), Source.telegram_username.is_not(None))
            .group_by(Source.region_code)
        ).all()
    )
    vk_counts = dict(
        session.execute(
            select(Source.region_code, func.count())
            .where(
                Source.region_code.is_not(None),
                (Source.vk_screen_name.is_not(None)) | (Source.vk_group_id.is_not(None)),
            )
            .group_by(Source.region_code)
        ).all()
    )
    rss_counts = dict(
        session.execute(
            select(Source.region_code, func.count(Feed.id))
            .join(Feed, Feed.source_id == Source.id)
            .where(Source.region_code.is_not(None), Feed.enabled.is_(True))
            .group_by(Source.region_code)
        ).all()
    )
    role_rows = session.execute(
        select(Source.region_code, Source.role, func.count())
        .where(Source.region_code.is_not(None))
        .group_by(Source.region_code, Source.role)
    ).all()
    roles_by_code: dict[str, dict[str, int]] = {}
    for code, role, count in role_rows:
        bucket = roles_by_code.setdefault(str(code), {"media": 0, "authority": 0, "public": 0})
        key = role if role in bucket else "public"
        if role in bucket:
            bucket[role] = int(count)
        else:
            bucket["public"] = bucket.get("public", 0) + int(count)
    article_counts = dict(
        session.execute(
            select(Source.region_code, func.count(Article.id))
            .join(Article, Article.source_id == Source.id)
            .where(Source.region_code.is_not(None))
            .group_by(Source.region_code)
        ).all()
    )
    items = []
    for code in sorted(FEDERAL_SUBJECT_CODES):
        name, district = names.get(code, (None, None))
        sources = int(source_counts.get(code, 0))
        roles = roles_by_code.get(code, {"media": 0, "authority": 0, "public": 0})
        items.append(
            {
                "region_code": code,
                "region": name,
                "federal_district": district,
                "sources": sources,
                "rss_enabled": int(rss_counts.get(code, 0)),
                "telegram": int(telegram_counts.get(code, 0)),
                "vk": int(vk_counts.get(code, 0)),
                "role_media": int(roles.get("media", 0)),
                "role_authority": int(roles.get("authority", 0)),
                "role_public": int(roles.get("public", 0)),
                "articles": int(article_counts.get(code, 0)),
                "covered": sources > 0,
            }
        )
    return items


def fulltext_totals(session: Session) -> tuple[int, int]:
    total = int(session.scalar(select(func.count()).select_from(Article)) or 0)
    length = func.coalesce(Article.text_length, func.length(Article.text))
    ready = int(session.scalar(select(func.count()).select_from(Article).where(length >= 500)) or 0)
    return ready, total


def dashboard(session: Session) -> dict:
    articles = session.scalar(select(func.count()).select_from(Article)) or 0
    fulltext_ready, _fulltext_total = fulltext_totals(session)
    sources = session.scalar(select(func.count()).select_from(Source)) or 0
    feeds_enabled = session.scalar(select(func.count()).select_from(Feed).where(Feed.enabled.is_(True))) or 0
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        day = func.strftime("%Y-%m-%d", Article.published_at, "+3 hours")
    else:
        day = func.to_char(Article.published_at + text("interval '3 hours'"), "YYYY-MM-DD")
    per_day = [
        {"key": str(key), "label": str(key), "count": int(count)}
        for key, count in session.execute(
            select(day, func.count())
            .where(Article.published_at.is_not(None))
            .group_by(day)
            .order_by(day)
        ).all()
        if key is not None
    ]
    per_source = [
        {"key": source_id, "label": name, "count": int(count)}
        for source_id, name, count in session.execute(
            select(Source.id, Source.name, func.count(Article.id))
            .join(Article, Article.source_id == Source.id)
            .group_by(Source.id, Source.name)
            .order_by(func.count(Article.id).desc(), Source.name)
        ).all()
    ]
    per_region = [
        {
            "key": code,
            "label": f"{code} {name}" if name else code,
            "count": int(count),
        }
        for code, name, count in session.execute(
            select(Source.region_code, Source.region, func.count(Article.id))
            .join(Article, Article.source_id == Source.id)
            .where(Source.region_code.is_not(None))
            .group_by(Source.region_code, Source.region)
            .order_by(Source.region_code)
        ).all()
    ]
    per_category = _named_counts(
        session.execute(
            select(Article.category, func.count())
            .where(Article.category.is_not(None))
            .group_by(Article.category)
            .order_by(func.count().desc(), Article.category)
        ).all()
    )
    per_sentiment = _named_counts(
        session.execute(
            select(Article.sentiment, func.count())
            .where(Article.sentiment.is_not(None))
            .group_by(Article.sentiment)
            .order_by(func.count().desc())
        ).all()
    )
    category_by_region = [
        {
            "key": f"{code}:{category}",
            "label": f"{code} {name or ''} · {category}".strip(),
            "count": int(count),
        }
        for code, name, category, count in session.execute(
            select(Source.region_code, Source.region, Article.category, func.count())
            .join(Article, Article.source_id == Source.id)
            .where(Source.region_code.is_not(None), Article.category.is_not(None))
            .group_by(Source.region_code, Source.region, Article.category)
            .order_by(func.count().desc())
            .limit(30)
        ).all()
    ]
    sentiment_by_source = [
        {
            "key": f"{source_id}:{sentiment}",
            "label": f"{name} · {sentiment}",
            "count": int(count),
        }
        for source_id, name, sentiment, count in session.execute(
            select(Source.id, Source.name, Article.sentiment, func.count())
            .join(Article, Article.source_id == Source.id)
            .where(Article.sentiment.is_not(None))
            .group_by(Source.id, Source.name, Article.sentiment)
            .order_by(func.count().desc())
            .limit(30)
        ).all()
    ]
    report = {
        "articles": int(articles),
        "fulltext_ready": fulltext_ready,
        "fulltext_share": (fulltext_ready / articles) if articles else 0,
        "sources": int(sources),
        "feeds_enabled": int(feeds_enabled),
        "per_day": per_day,
        "per_source": per_source,
        "per_region": per_region,
        "per_category": per_category,
        "per_sentiment": per_sentiment,
        "category_by_region": category_by_region,
        "sentiment_by_source": sentiment_by_source,
        "engine": "sql",
    }
    if dialect == "postgresql":
        overlaid = _duckdb_overlay(session)
        if overlaid:
            report.update(overlaid)
            report["engine"] = "duckdb"
    return report


def _duckdb_overlay(session: Session) -> dict | None:
    """Aggregates via DuckDB's Postgres scanner. SQL dashboard stays if the extension is unavailable."""
    try:
        import duckdb
    except ImportError:
        return None
    raw = session.get_bind().url.render_as_string(hide_password=False)
    dsn = raw.replace("postgresql+psycopg", "postgres").replace("postgresql+psycopg2", "postgres")
    connection = duckdb.connect()
    try:
        connection.execute("INSTALL postgres; LOAD postgres;")
        connection.execute(f"ATTACH '{dsn}' AS pg (TYPE POSTGRES, READ_ONLY)")
        per_day = [
            {"key": str(key), "label": str(key), "count": int(count)}
            for key, count in connection.execute(
                "SELECT strftime(published_at, '%Y-%m-%d'), count(*) FROM pg.articles WHERE published_at IS NOT NULL GROUP BY 1 ORDER BY 1"
            ).fetchall()
        ]
        per_category = [
            {"key": str(key), "label": str(key), "count": int(count)}
            for key, count in connection.execute(
                "SELECT category, count(*) FROM pg.articles WHERE category IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"
            ).fetchall()
        ]
        per_sentiment = [
            {"key": str(key), "label": str(key), "count": int(count)}
            for key, count in connection.execute(
                "SELECT sentiment, count(*) FROM pg.articles WHERE sentiment IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"
            ).fetchall()
        ]
    except Exception:
        return None
    finally:
        connection.close()
    return {"per_day": per_day, "per_category": per_category, "per_sentiment": per_sentiment}


def _named_counts(rows) -> list[dict]:
    return [{"key": str(key), "label": str(key), "count": int(count)} for key, count in rows]
