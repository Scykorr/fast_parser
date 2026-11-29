"""Daily extractive digest by region / category / query. No LLM by default."""

from __future__ import annotations

import html
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.search_filters import ArticleFilters, apply_article_filters
from fast_parser.textutil import normalize_ws
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)

MOSCOW = ZoneInfo("Europe/Moscow")
POSSIBLE = "possible"
REVIEW = "review"


@dataclass
class DigestCluster:
    title: str
    summary: str
    source_count: int
    sources: list[str]
    urls: list[str]
    category: str | None = None
    sentiment: str | None = None
    article_ids: list[int] = field(default_factory=list)
    event_id: str | None = None


@dataclass
class DigestSuspicious:
    title: str
    label: str
    score: float | None
    reasons: list[str]
    url: str
    source: str


@dataclass
class DigestReport:
    day: date
    region: str | None
    category: str | None
    query: str | None
    articles: int
    clusters: list[DigestCluster]
    sentiment: dict[str, int]
    categories: dict[str, int]
    suspicious: list[DigestSuspicious]
    ollama_blurb: str | None = None


@dataclass
class DigestTarget:
    region: str | None = None
    category: str | None = None
    query: str | None = None


def default_digest_day(*, now: datetime | None = None) -> date:
    """Yesterday in Moscow if before noon, otherwise today."""
    stamp = now or utcnow()
    local = stamp.astimezone(MOSCOW)
    if local.hour < 12:
        return (local - timedelta(days=1)).date()
    return local.date()


def build_digest(
    session: Session,
    *,
    day: date | None = None,
    region: str | None = None,
    region_code: str | None = None,
    category: str | None = None,
    query: str | None = None,
    limit_clusters: int = 15,
    ollama: bool = False,
    ollama_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "qwen3:8b",
) -> DigestReport:
    day = day or default_digest_day()
    filters = ArticleFilters(
        date_from=day,
        date_to=day,
        date_on="published",
        regions=[region] if region else [],
        region_codes=[region_code] if region_code else [],
        categories=[category] if category else [],
        text=query,
        limit=10**9,
        sort="date",
    )
    stmt = select(Article, Source).join(Source, Source.id == Article.source_id)
    stmt = apply_article_filters(session, stmt, filters)
    rows = list(session.execute(stmt).all())

    by_event: dict[str, list[tuple[Article, Source]]] = defaultdict(list)
    by_hash: dict[str, list[tuple[Article, Source]]] = defaultdict(list)
    by_title: dict[str, list[tuple[Article, Source]]] = defaultdict(list)
    for article, source in rows:
        if article.event_id:
            by_event[article.event_id].append((article, source))
        if article.content_hash:
            by_hash[article.content_hash].append((article, source))
        key = normalize_ws(article.title or "").casefold()
        if key:
            by_title[key].append((article, source))

    used: set[int] = set()
    clusters: list[DigestCluster] = []
    candidates: list[list[tuple[Article, Source]]] = []
    # Prefer vector/event clusters when present; fall back to hash/title.
    for group in by_event.values():
        candidates.append(group)
    for group in by_hash.values():
        candidates.append(group)
    for group in by_title.values():
        if len(group) >= 2:
            candidates.append(group)
    candidates.sort(key=lambda g: (-len({a.source_id for a, _ in g}), -len(g)))

    for group in candidates:
        ids = {article.id for article, _ in group if article.id is not None}
        if ids & used:
            continue
        used |= ids
        clusters.append(_cluster_from_group(group))

    for article, source in rows:
        if article.id in used:
            continue
        used.add(article.id)
        clusters.append(_cluster_from_group([(article, source)]))

    clusters.sort(key=lambda item: (-item.source_count, item.title.casefold()))
    clusters = clusters[: max(1, limit_clusters)] if clusters else []

    sentiment = Counter((a.sentiment or "unknown") for a, _ in rows)
    categories = Counter((a.category or "без рубрики") for a, _ in rows)
    suspicious = [
        DigestSuspicious(
            title=article.title or "",
            label=article.fake_label or "",
            score=article.fake_score,
            reasons=_reasons(article),
            url=article.url,
            source=source.name,
        )
        for article, source in rows
        if article.fake_label in {POSSIBLE, REVIEW}
    ]
    suspicious.sort(key=lambda item: (-(item.score or 0), item.label != POSSIBLE, item.title))

    blurb = None
    if ollama and clusters:
        blurb = _ollama_blurb(
            day=day,
            clusters=clusters[:8],
            base_url=ollama_url.rstrip("/"),
            model=ollama_model,
        )

    return DigestReport(
        day=day,
        region=region or region_code,
        category=category,
        query=query,
        articles=len(rows),
        clusters=clusters,
        sentiment=dict(sorted(sentiment.items(), key=lambda kv: (-kv[1], kv[0]))),
        categories=dict(sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))),
        suspicious=suspicious[:20],
        ollama_blurb=blurb,
    )


def render_markdown(report: DigestReport) -> str:
    lines = [
        f"# Сводка за {report.day.isoformat()}",
    ]
    scope = []
    if report.region:
        scope.append(f"регион: {report.region}")
    if report.category:
        scope.append(f"рубрика: {report.category}")
    if report.query:
        scope.append(f"запрос: «{report.query}»")
    if scope:
        lines.append("")
        lines.append("Фильтры: " + "; ".join(scope))
    lines.append("")
    lines.append(f"Статей в выборке: **{report.articles}**. Кластеров: **{len(report.clusters)}**.")
    if report.ollama_blurb:
        lines.extend(["", "## Краткий пересказ (Ollama)", "", report.ollama_blurb.strip()])
    lines.extend(["", "## Главные события", ""])
    if not report.clusters:
        lines.append("За выбранный день подходящих новостей нет.")
    for index, cluster in enumerate(report.clusters, 1):
        lines.append(f"### {index}. {cluster.title}")
        lines.append("")
        lines.append(cluster.summary)
        lines.append("")
        lines.append(
            f"Источников: **{cluster.source_count}** ({', '.join(cluster.sources[:8])}"
            + ("…" if len(cluster.sources) > 8 else "")
            + ")."
        )
        for url in cluster.urls[:5]:
            lines.append(f"- {url}")
        lines.append("")
    lines.extend(["## Тональность", ""])
    if report.sentiment:
        for key, count in report.sentiment.items():
            lines.append(f"- {key}: {count}")
    else:
        lines.append("Нет данных.")
    lines.extend(["", "## Рубрики", ""])
    if report.categories:
        for key, count in report.categories.items():
            lines.append(f"- {key}: {count}")
    else:
        lines.append("Нет данных.")
    lines.extend(["", "## Подозрительные", ""])
    if not report.suspicious:
        lines.append("Нет пометок possible / review.")
    else:
        for item in report.suspicious:
            label = "возможно фейк" if item.label == POSSIBLE else "требует проверки"
            reason = "; ".join(item.reasons) if item.reasons else "—"
            lines.append(f"- **{label}** ({item.score}): {item.title} — {item.source}. {reason}")
            lines.append(f"  {item.url}")
    lines.append("")
    return "\n".join(lines)


def render_html(report: DigestReport) -> str:
    body_parts = [
        f"<h1>Сводка за {html.escape(report.day.isoformat())}</h1>",
    ]
    scope = []
    if report.region:
        scope.append(f"регион: {html.escape(report.region)}")
    if report.category:
        scope.append(f"рубрика: {html.escape(report.category)}")
    if report.query:
        scope.append(f"запрос: «{html.escape(report.query)}»")
    if scope:
        body_parts.append("<p>Фильтры: " + "; ".join(scope) + "</p>")
    body_parts.append(
        f"<p>Статей в выборке: <strong>{report.articles}</strong>. "
        f"Кластеров: <strong>{len(report.clusters)}</strong>.</p>"
    )
    if report.ollama_blurb:
        body_parts.append("<h2>Краткий пересказ (Ollama)</h2>")
        body_parts.append(f"<p>{html.escape(report.ollama_blurb)}</p>")
    body_parts.append("<h2>Главные события</h2>")
    if not report.clusters:
        body_parts.append("<p>За выбранный день подходящих новостей нет.</p>")
    for index, cluster in enumerate(report.clusters, 1):
        body_parts.append(f"<h3>{index}. {html.escape(cluster.title)}</h3>")
        body_parts.append(f"<p>{html.escape(cluster.summary)}</p>")
        body_parts.append(
            f"<p>Источников: <strong>{cluster.source_count}</strong> "
            f"({html.escape(', '.join(cluster.sources[:8]))}"
            f"{'…' if len(cluster.sources) > 8 else ''}).</p>"
        )
        body_parts.append("<ul>")
        for url in cluster.urls[:5]:
            safe = html.escape(url, quote=True)
            body_parts.append(f'<li><a href="{safe}">{html.escape(url)}</a></li>')
        body_parts.append("</ul>")
    body_parts.append("<h2>Тональность</h2><ul>")
    if report.sentiment:
        for key, count in report.sentiment.items():
            body_parts.append(f"<li>{html.escape(key)}: {count}</li>")
    else:
        body_parts.append("<li>Нет данных.</li>")
    body_parts.append("</ul><h2>Рубрики</h2><ul>")
    if report.categories:
        for key, count in report.categories.items():
            body_parts.append(f"<li>{html.escape(key)}: {count}</li>")
    else:
        body_parts.append("<li>Нет данных.</li>")
    body_parts.append("</ul><h2>Подозрительные</h2>")
    if not report.suspicious:
        body_parts.append("<p>Нет пометок possible / review.</p>")
    else:
        body_parts.append("<ul>")
        for item in report.suspicious:
            label = "возможно фейк" if item.label == POSSIBLE else "требует проверки"
            reason = html.escape("; ".join(item.reasons) if item.reasons else "—")
            body_parts.append(
                f"<li><strong>{label}</strong> ({item.score}): "
                f"{html.escape(item.title)} — {html.escape(item.source)}. {reason}<br>"
                f'<a href="{html.escape(item.url, quote=True)}">{html.escape(item.url)}</a></li>'
            )
        body_parts.append("</ul>")
    body = "\n".join(body_parts)
    return (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        f"<title>Сводка {html.escape(report.day.isoformat())}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:52rem;margin:1.5rem auto;padding:0 1rem;"
        "line-height:1.45} a{word-break:break-all}</style></head><body>\n"
        f"{body}\n</body></html>\n"
    )


def write_digest(report: DigestReport, out: Path, *, fmt: str) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    text = render_html(report) if fmt == "html" else render_markdown(report)
    out.write_text(text, encoding="utf-8")
    return out


def digest_filename(report: DigestReport, *, fmt: str) -> str:
    parts = [report.day.isoformat()]
    if report.region:
        parts.append(_slug(report.region))
    if report.category:
        parts.append(_slug(report.category))
    if report.query:
        parts.append(_slug(report.query)[:32])
    return "digest_" + "_".join(parts) + ("." + fmt)


def parse_digest_targets(*, regions_text: str | None, categories_text: str | None) -> list[DigestTarget]:
    """One target per region and/or category line; empty lists → one overall digest."""
    regions = [line.strip() for line in (regions_text or "").splitlines() if line.strip()]
    categories = [line.strip() for line in (categories_text or "").splitlines() if line.strip()]
    if not regions and not categories:
        return [DigestTarget()]
    if regions and categories:
        return [DigestTarget(region=region, category=category) for region in regions for category in categories]
    if regions:
        return [DigestTarget(region=region) for region in regions]
    return [DigestTarget(category=category) for category in categories]


def maybe_run_scheduled_digests(settings, *, force: bool = False) -> list[Path]:
    """Write daily digests when enabled and Moscow time has passed digest_at."""
    from fast_parser.schedule_util import apply_schedule_defaults
    from fast_parser.service import open_session

    session = open_session(settings)
    written: list[Path] = []
    try:
        state = apply_schedule_defaults(session, settings)
        if not force and not state.digest_enabled:
            return []
        now_local = utcnow().astimezone(MOSCOW)
        day = (now_local - timedelta(days=1)).date()
        if not force:
            hour, minute = _parse_hhmm(state.digest_at or "07:00")
            if (now_local.hour, now_local.minute) < (hour, minute):
                return []
            if state.digest_last_day == day.isoformat():
                return []
        fmt = (state.digest_format or "md").lower()
        if fmt not in {"md", "html"}:
            fmt = "md"
        out_dir = Path(state.digest_dir or "data/digests")
        if not out_dir.is_absolute():
            out_dir = Path(settings.config_path).resolve().parent.parent / out_dir
        targets = parse_digest_targets(
            regions_text=state.digest_regions,
            categories_text=state.digest_categories,
        )
        for target in targets:
            report = build_digest(
                session,
                day=day,
                region=target.region,
                category=target.category,
                query=target.query,
            )
            path = out_dir / digest_filename(report, fmt=fmt)
            write_digest(report, path, fmt=fmt)
            written.append(path)
            log.info("digest: %s → %s", report.day, path)
        state.digest_last_day = day.isoformat()
        session.commit()
    finally:
        session.close()
    return written


def _parse_hhmm(value: str) -> tuple[int, int]:
    text = (value or "07:00").strip()
    match = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if not match:
        return 7, 0
    hour = min(23, max(0, int(match.group(1))))
    minute = min(59, max(0, int(match.group(2))))
    return hour, minute


def _slug(value: str) -> str:
    return re.sub(r"[^\w\-]+", "_", value, flags=re.UNICODE).strip("_")[:40] or "x"


def _cluster_from_group(group: list[tuple[Article, Source]]) -> DigestCluster:
    group = sorted(
        group,
        key=lambda pair: (
            -len(pair[0].text or ""),
            pair[0].published_at or datetime.min.replace(tzinfo=timezone.utc),
        ),
    )
    lead_article, _lead_source = group[0]
    sources = []
    seen = set()
    urls = []
    for article, source in group:
        if source.name not in seen:
            seen.add(source.name)
            sources.append(source.name)
        if article.url and article.url not in urls:
            urls.append(article.url)
    event_ids = {article.event_id for article, _ in group if article.event_id}
    return DigestCluster(
        title=lead_article.title or "Без заголовка",
        summary=_extract_summary(lead_article.text or lead_article.summary or lead_article.title or ""),
        source_count=len(seen),
        sources=sources,
        urls=urls[:8],
        category=lead_article.category,
        sentiment=lead_article.sentiment,
        article_ids=[article.id for article, _ in group if article.id is not None],
        event_id=next(iter(event_ids)) if len(event_ids) == 1 else None,
    )


def _extract_summary(text: str, *, max_sentences: int = 2, max_chars: int = 420) -> str:
    body = normalize_ws(text)
    if not body:
        return ""
    parts = re.split(r"(?<=[.!?…])\s+", body)
    picked = []
    for part in parts:
        if not part.strip():
            continue
        picked.append(part.strip())
        if len(picked) >= max_sentences:
            break
    summary = " ".join(picked) if picked else body
    if len(summary) > max_chars:
        return summary[: max_chars - 1].rstrip() + "…"
    return summary


def _reasons(article: Article) -> list[str]:
    extra = article.extra or {}
    risk = extra.get("risk") if isinstance(extra, dict) else None
    if isinstance(risk, dict):
        reasons = risk.get("reasons") or []
        return [str(item) for item in reasons]
    return []


def _ollama_blurb(*, day: date, clusters: list[DigestCluster], base_url: str, model: str) -> str:
    import httpx

    bullets = "\n".join(f"- {c.title}: {c.summary}" for c in clusters)
    prompt = (
        f"Сделай краткий пересказ новостной сводки за {day.isoformat()} на русском, "
        "3–6 предложений, без выдумок, только по пунктам:\n"
        f"{bullets}"
    )
    try:
        response = httpx.post(
            f"{base_url}/api/chat",
            json={
                "model": model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": "Ты кратко пересказываешь сводку новостей."},
                    {"role": "user", "content": prompt},
                ],
            },
            timeout=60,
        )
        response.raise_for_status()
        payload = response.json()
        message = payload.get("message") or {}
        return str(message.get("content") or "").strip() or "Ollama вернула пустой ответ."
    except Exception as exc:
        return f"Ollama недоступна ({exc}). Сводка выше — экстрактивная."
