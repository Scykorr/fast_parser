"""Time-series trends for the web dashboard.

Aggregates filtered articles by day (or week for long ranges). Prefers SQL
GROUP BY in the live DB; DuckDB is used as an optional overlay for Postgres.
Used by ``/trends`` and ``/api/trends``.
"""

from __future__ import annotations

import csv
import io
import logging
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.search_filters import ArticleFilters, apply_article_filters, resolve_period

log = logging.getLogger(__name__)

SENTIMENT_KEYS = ("positive", "neutral", "negative")
RISK_KEYS = ("possible", "review")
TOP_CATEGORIES = 8
TOP_REGIONS = 15
WEEK_SWITCH_DAYS = 60


@dataclass
class SeriesPoint:
    bucket: str
    values: dict[str, float]


@dataclass
class RegionRow:
    region: str
    region_code: str | None
    federal_district: str | None
    articles: int
    negative: int
    negative_share: float
    suspicious: int
    injections: int


@dataclass
class TrendsReport:
    grain: str  # day | week
    date_from: str | None
    date_to: str | None
    articles: int
    buckets: list[str]
    totals: dict[str, float]
    by_category: list[SeriesPoint]
    by_sentiment: list[SeriesPoint]
    by_risk: list[SeriesPoint]
    by_injection: list[SeriesPoint]
    by_events: list[SeriesPoint]
    category_keys: list[str]
    top_regions: list[RegionRow]
    heat: dict[str, Any]
    elapsed_seconds: float = 0.0
    engine: str = "sql"

    def as_dict(self) -> dict:
        return {
            "grain": self.grain,
            "date_from": self.date_from,
            "date_to": self.date_to,
            "articles": self.articles,
            "buckets": self.buckets,
            "totals": self.totals,
            "by_category": [asdict(p) for p in self.by_category],
            "by_sentiment": [asdict(p) for p in self.by_sentiment],
            "by_risk": [asdict(p) for p in self.by_risk],
            "by_injection": [asdict(p) for p in self.by_injection],
            "by_events": [asdict(p) for p in self.by_events],
            "category_keys": self.category_keys,
            "top_regions": [asdict(r) for r in self.top_regions],
            "heat": self.heat,
            "elapsed_seconds": self.elapsed_seconds,
            "engine": self.engine,
        }


def build_trends(session: Session, filters: ArticleFilters | None = None) -> TrendsReport:
    started = time.perf_counter()
    filters = resolve_period(filters or ArticleFilters(limit=10**9, period="30d"))
    filters.limit = 10**9
    filters.offset = 0
    grain = _grain_for_filters(filters)
    report = _aggregate_sql(session, filters, grain=grain)
    report.elapsed_seconds = time.perf_counter() - started
    return report


def export_trends_csv(report: TrendsReport) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    header = [
        "bucket",
        "articles",
        "positive",
        "neutral",
        "negative",
        "possible",
        "review",
        "injections",
        "events",
        "multi_source_events",
    ] + [f"cat:{key}" for key in report.category_keys]
    writer.writerow(header)
    sent = {p.bucket: p.values for p in report.by_sentiment}
    risk = {p.bucket: p.values for p in report.by_risk}
    inj = {p.bucket: p.values for p in report.by_injection}
    ev = {p.bucket: p.values for p in report.by_events}
    cat = {p.bucket: p.values for p in report.by_category}
    for bucket in report.buckets:
        arts = int(ev.get(bucket, {}).get("articles", 0)) or sum(
            int(v) for v in cat.get(bucket, {}).values()
        )
        row = [
            bucket,
            arts,
            int(sent.get(bucket, {}).get("positive", 0)),
            int(sent.get(bucket, {}).get("neutral", 0)),
            int(sent.get(bucket, {}).get("negative", 0)),
            int(risk.get(bucket, {}).get("possible", 0)),
            int(risk.get(bucket, {}).get("review", 0)),
            int(inj.get(bucket, {}).get("injections", 0)),
            int(ev.get(bucket, {}).get("events", 0)),
            int(ev.get(bucket, {}).get("multi_source_events", 0)),
        ]
        for key in report.category_keys:
            row.append(int(cat.get(bucket, {}).get(key, 0)))
        writer.writerow(row)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def export_trends_xlsx(report: TrendsReport, path: Path) -> Path:
    import xlsxwriter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    book = xlsxwriter.Workbook(str(path))
    try:
        ws = book.add_worksheet("Тренды")
        header = [
            "Период",
            "Статей",
            "Позитив",
            "Нейтрал",
            "Негатив",
            "Возможно фейк",
            "Требует проверки",
            "Вбросы",
            "События",
            "События ≥2 ист.",
        ] + [f"Рубрика: {k}" for k in report.category_keys]
        for col, name in enumerate(header):
            ws.write(0, col, name)
        sent = {p.bucket: p.values for p in report.by_sentiment}
        risk = {p.bucket: p.values for p in report.by_risk}
        inj = {p.bucket: p.values for p in report.by_injection}
        ev = {p.bucket: p.values for p in report.by_events}
        cat = {p.bucket: p.values for p in report.by_category}
        for row_i, bucket in enumerate(report.buckets, start=1):
            arts = int(ev.get(bucket, {}).get("articles", 0)) or sum(
                int(v) for v in cat.get(bucket, {}).values()
            )
            values = [
                bucket,
                arts,
                int(sent.get(bucket, {}).get("positive", 0)),
                int(sent.get(bucket, {}).get("neutral", 0)),
                int(sent.get(bucket, {}).get("negative", 0)),
                int(risk.get(bucket, {}).get("possible", 0)),
                int(risk.get(bucket, {}).get("review", 0)),
                int(inj.get(bucket, {}).get("injections", 0)),
                int(ev.get(bucket, {}).get("events", 0)),
                int(ev.get(bucket, {}).get("multi_source_events", 0)),
            ] + [int(cat.get(bucket, {}).get(k, 0)) for k in report.category_keys]
            for col, value in enumerate(values):
                ws.write(row_i, col, value)

        regions = book.add_worksheet("Регионы")
        for col, name in enumerate(
            ["Регион", "Код", "ФО", "Статей", "Негатив", "Доля негатива", "Подозрительные", "Вбросы"]
        ):
            regions.write(0, col, name)
        for row_i, item in enumerate(report.top_regions, start=1):
            regions.write_row(
                row_i,
                0,
                [
                    item.region,
                    item.region_code or "",
                    item.federal_district or "",
                    item.articles,
                    item.negative,
                    round(item.negative_share, 4),
                    item.suspicious,
                    item.injections,
                ],
            )

        heat = book.add_worksheet("Тепловая")
        heat_regions = report.heat.get("regions") or []
        heat_buckets = report.heat.get("buckets") or []
        matrix = report.heat.get("matrix") or []
        heat.write(0, 0, "Регион")
        for col, bucket in enumerate(heat_buckets, start=1):
            heat.write(0, col, bucket)
        for row_i, region in enumerate(heat_regions, start=1):
            heat.write(row_i, 0, region)
            row_vals = matrix[row_i - 1] if row_i - 1 < len(matrix) else []
            for col, value in enumerate(row_vals, start=1):
                heat.write(row_i, col, int(value or 0))
    finally:
        book.close()
    return path


def _grain_for_filters(filters: ArticleFilters) -> str:
    if filters.date_from and filters.date_to:
        if (filters.date_to - filters.date_from).days >= WEEK_SWITCH_DAYS:
            return "week"
        return "day"
    if filters.period == "365d":
        return "week"
    if filters.period == "all":
        return "week"
    return "day"


def _filtered_base(session: Session, filters: ArticleFilters):
    stamp = func.coalesce(Article.published_at, Article.fetched_at)
    stmt = (
        select(
            Article.id.label("id"),
            Article.category.label("category"),
            Article.sentiment.label("sentiment"),
            Article.fake_label.label("fake_label"),
            Article.content_origin.label("content_origin"),
            Article.event_id.label("event_id"),
            Article.source_id.label("source_id"),
            Article.extra.label("extra"),
            Source.region.label("region"),
            Source.region_code.label("region_code"),
            Source.federal_district.label("federal_district"),
            Source.role.label("role"),
            stamp.label("stamp"),
        )
        .join(Source, Source.id == Article.source_id)
        .where(stamp.is_not(None))
    )
    return apply_article_filters(session, stmt, filters)


def _aggregate_sql(session: Session, filters: ArticleFilters, *, grain: str) -> TrendsReport:
    """Stream only the columns we need, aggregate in Python (bounded by filter).

    For typical windows this is a few thousand to tens of thousands of light
    rows. Avoids ORM identity map overhead via yield_per + mappings.
    """
    base = _filtered_base(session, filters)
    rows = []
    result = session.execute(base)
    # mappings() keeps memory flatter than ORM entities
    for mapping in result.mappings().yield_per(5000):
        stamp = mapping["stamp"]
        if stamp is None:
            continue
        if getattr(stamp, "tzinfo", None) is None and isinstance(stamp, datetime):
            stamp = stamp.replace(tzinfo=timezone.utc)
        if isinstance(stamp, datetime):
            day = stamp.astimezone(timezone.utc).date()
        elif isinstance(stamp, date):
            day = stamp
        else:
            day = date.fromisoformat(str(stamp)[:10])
        bucket = _bucket_of(day, grain)
        origin = mapping["content_origin"] or "rss"
        role = mapping["role"] or ""
        fake = mapping["fake_label"] or ""
        rows.append(
            {
                "bucket": bucket,
                "category": mapping["category"] or "без рубрики",
                "sentiment": mapping["sentiment"] or "unknown",
                "fake_label": fake,
                "event_id": mapping["event_id"] or "",
                "source_id": mapping["source_id"],
                "region": mapping["region"] or "федеральные / без региона",
                "region_code": mapping["region_code"] or "",
                "federal_district": mapping["federal_district"] or "",
                "injection": 1
                if _is_injection(mapping["extra"], origin, role, fake)
                else 0,
            }
        )

    if not rows:
        return _empty_report(grain, filters)

    buckets = sorted({r["bucket"] for r in rows})
    cat_counter = Counter(r["category"] for r in rows)
    top_cats = [name for name, _ in cat_counter.most_common(TOP_CATEGORIES)]
    category_keys = top_cats + (["прочее"] if any(c not in top_cats for c in cat_counter) else [])

    event_sources: dict[str, set[str]] = defaultdict(set)
    event_first: dict[str, str] = {}
    for row in rows:
        eid = row["event_id"]
        if not eid:
            continue
        event_sources[eid].add(row["source_id"])
        if eid not in event_first or row["bucket"] < event_first[eid]:
            event_first[eid] = row["bucket"]
    multi_events = {eid for eid, srcs in event_sources.items() if len(srcs) >= 2}

    by_bucket = defaultdict(list)
    for row in rows:
        by_bucket[row["bucket"]].append(row)

    by_category: list[SeriesPoint] = []
    by_sentiment: list[SeriesPoint] = []
    by_risk: list[SeriesPoint] = []
    by_injection: list[SeriesPoint] = []
    by_events: list[SeriesPoint] = []

    for bucket in buckets:
        items = by_bucket[bucket]
        cat_vals = {k: 0 for k in category_keys}
        for row in items:
            key = row["category"] if row["category"] in top_cats else "прочее"
            if key in cat_vals:
                cat_vals[key] += 1
        by_category.append(SeriesPoint(bucket=bucket, values=cat_vals))

        sent_vals = {k: 0 for k in SENTIMENT_KEYS}
        for row in items:
            if row["sentiment"] in sent_vals:
                sent_vals[row["sentiment"]] += 1
        sent_vals["articles"] = len(items)
        by_sentiment.append(SeriesPoint(bucket=bucket, values=sent_vals))

        risk_vals = {k: 0 for k in RISK_KEYS}
        for row in items:
            if row["fake_label"] in risk_vals:
                risk_vals[row["fake_label"]] += 1
        by_risk.append(SeriesPoint(bucket=bucket, values=risk_vals))

        by_injection.append(
            SeriesPoint(bucket=bucket, values={"injections": sum(r["injection"] for r in items)})
        )
        events_here = {r["event_id"] for r in items if r["event_id"]}
        multi_new = sum(1 for eid in events_here if eid in multi_events and event_first.get(eid) == bucket)
        by_events.append(
            SeriesPoint(
                bucket=bucket,
                values={
                    "articles": len(items),
                    "events": len(events_here),
                    "multi_source_events": multi_new,
                },
            )
        )

    region_stats: dict[str, dict] = {}
    for row in rows:
        slot = region_stats.setdefault(
            row["region"],
            {
                "region_code": row["region_code"],
                "federal_district": row["federal_district"],
                "articles": 0,
                "negative": 0,
                "suspicious": 0,
                "injections": 0,
            },
        )
        slot["articles"] += 1
        if row["sentiment"] == "negative":
            slot["negative"] += 1
        if row["fake_label"] in RISK_KEYS:
            slot["suspicious"] += 1
        slot["injections"] += row["injection"]

    top_regions = [
        RegionRow(
            region=name,
            region_code=data["region_code"] or None,
            federal_district=data["federal_district"] or None,
            articles=data["articles"],
            negative=data["negative"],
            negative_share=data["negative"] / data["articles"] if data["articles"] else 0.0,
            suspicious=data["suspicious"],
            injections=data["injections"],
        )
        for name, data in sorted(region_stats.items(), key=lambda item: -item[1]["articles"])[:TOP_REGIONS]
    ]

    heat_regions = [r.region for r in top_regions[:10]]
    heat_buckets = buckets[-30:] if len(buckets) > 30 else buckets
    matrix = [
        [sum(1 for r in by_bucket[bucket] if r["region"] == region) for bucket in heat_buckets]
        for region in heat_regions
    ]

    return TrendsReport(
        grain=grain,
        date_from=filters.date_from.isoformat() if filters.date_from else None,
        date_to=filters.date_to.isoformat() if filters.date_to else None,
        articles=len(rows),
        buckets=buckets,
        totals={
            "articles": len(rows),
            "possible": sum(p.values.get("possible", 0) for p in by_risk),
            "review": sum(p.values.get("review", 0) for p in by_risk),
            "injections": sum(p.values.get("injections", 0) for p in by_injection),
            "events": len(event_sources),
            "multi_source_events": len(multi_events),
            "negative": sum(1 for r in rows if r["sentiment"] == "negative"),
        },
        by_category=by_category,
        by_sentiment=by_sentiment,
        by_risk=by_risk,
        by_injection=by_injection,
        by_events=by_events,
        category_keys=category_keys,
        top_regions=top_regions,
        heat={"regions": heat_regions, "buckets": heat_buckets, "matrix": matrix},
        engine="sql",
    )


def _bucket_of(day: date, grain: str) -> str:
    if grain == "day":
        return day.isoformat()
    monday = day - timedelta(days=day.weekday())
    return monday.isoformat()


def _is_injection(extra, origin, role, fake_label) -> bool:
    blob = extra or {}
    risk = blob.get("risk") if isinstance(blob, dict) else None
    reasons = (risk or {}).get("reasons") if isinstance(risk, dict) else None
    if isinstance(reasons, list):
        for reason in reasons:
            text = str(reason).casefold()
            if "анонимн" in text or "public telegram" in text:
                return True
    if fake_label in RISK_KEYS and (origin or "") in {"telegram", "vk"} and (role or "") == "public":
        return True
    return False


def _empty_report(grain: str, filters: ArticleFilters) -> TrendsReport:
    return TrendsReport(
        grain=grain,
        date_from=filters.date_from.isoformat() if filters.date_from else None,
        date_to=filters.date_to.isoformat() if filters.date_to else None,
        articles=0,
        buckets=[],
        totals={
            "articles": 0,
            "possible": 0,
            "review": 0,
            "injections": 0,
            "events": 0,
            "multi_source_events": 0,
            "negative": 0,
        },
        by_category=[],
        by_sentiment=[],
        by_risk=[],
        by_injection=[],
        by_events=[],
        category_keys=[],
        top_regions=[],
        heat={"regions": [], "buckets": [], "matrix": []},
        engine="sql",
    )
