"""Cluster similar articles into events by vector proximity.

With extra ``ml`` uses rubert-tiny2 embeddings (title + lead text).
Without ml falls back to hashed character n-grams + token/number features.
Online assignment in a sliding time window; prefers not merging distinct events.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import struct
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.textutil import normalize_ws
from fast_parser.timeutil import utcnow

log = logging.getLogger(__name__)

_WORD = re.compile(r"[0-9]+|[A-Za-zА-Яа-яЁё]+", re.UNICODE)
_CAPS = re.compile(r"(?<![A-Za-zА-Яа-яЁё])[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё\-]{2,}")


@dataclass
class ClusterSettings:
    enabled: bool = True
    window_hours: int = 48
    threshold: float = 0.78
    # Lexical vectors are denser/noisier than rubert; prefer precision over recall.
    threshold_lexical: float = 0.50
    model: str = "cointegrated/rubert-tiny2"
    use_embeddings: bool = True
    text_chars: int = 420
    hash_dims: int = 2048


@dataclass
class ClusterReport:
    seen: int = 0
    assigned: int = 0
    created: int = 0
    method: str = "lexical"
    events: int = 0
    multi_source_events: int = 0
    mean_sources: float = 0.0
    share_multi: float = 0.0
    elapsed_seconds: float = 0.0

    def summary(self) -> str:
        return (
            f"Кластеризация ({self.method}): статей {self.seen}, "
            f"событий {self.events}, с ≥2 источниками {self.multi_source_events} "
            f"({self.share_multi * 100:.1f}%), средний размер {self.mean_sources:.2f}, "
            f"новых событий {self.created}, время {self.elapsed_seconds:.2f} с"
        )


@dataclass
class _EventState:
    event_id: str
    centroid: list[float]
    # Keep the first vector as a stable prototype so online blending cannot
    # chain-merge unrelated stories into one drifting centroid.
    prototype: list[float] = field(default_factory=list)
    count: int = 1
    source_ids: set[str] = field(default_factory=set)
    last_published: datetime | None = None


def settings_from_app(settings) -> ClusterSettings:
    raw = getattr(getattr(settings, "pipeline", None), "cluster", None)
    if raw is None:
        return ClusterSettings()
    return ClusterSettings(
        enabled=bool(getattr(raw, "enabled", True)),
        window_hours=int(getattr(raw, "window_hours", 48)),
        threshold=float(getattr(raw, "threshold", 0.78)),
        threshold_lexical=float(getattr(raw, "threshold_lexical", 0.72)),
        model=str(getattr(raw, "model", "cointegrated/rubert-tiny2")),
        use_embeddings=bool(getattr(raw, "use_embeddings", True)),
        text_chars=int(getattr(raw, "text_chars", 420)),
        hash_dims=int(getattr(raw, "hash_dims", 2048)),
    )


def cluster_text(title: str, text: str, *, text_chars: int = 420) -> str:
    lead = normalize_ws(text or "")[: max(0, text_chars)]
    head = normalize_ws(title or "")
    return f"{head}\n{lead}".strip()


def run_clustering(
    session: Session,
    *,
    cfg: ClusterSettings | None = None,
    rebuild: bool = False,
    since: datetime | date | None = None,
    only_missing: bool = True,
) -> ClusterReport:
    import time

    try:
        from fast_parser.ml_cache import ensure_ml_cache

        ensure_ml_cache()
    except Exception:
        pass

    cfg = cfg or ClusterSettings()
    started = time.perf_counter()
    encoder = _build_encoder(cfg)
    method = encoder.name
    threshold = cfg.threshold if method == "embedding" else cfg.threshold_lexical

    if rebuild:
        for article in session.scalars(select(Article).where(Article.event_id.is_not(None))):
            article.event_id = None
        session.commit()

    stmt = select(Article).order_by(Article.published_at.asc(), Article.id.asc())
    if since is not None:
        day = _as_utc(since)
        stmt = stmt.where(
            or_(Article.published_at >= day, Article.published_at.is_(None), Article.fetched_at >= day)
        )
    if only_missing and not rebuild:
        stmt = stmt.where(Article.event_id.is_(None))
    articles = list(session.scalars(stmt))

    # Seed active events from recent already-clustered neighbours when incremental.
    events: dict[str, _EventState] = {}
    if only_missing and not rebuild and articles:
        window_start = utcnow() - timedelta(hours=cfg.window_hours)
        existing = list(
            session.scalars(
                select(Article)
                .where(Article.event_id.is_not(None))
                .where(
                    or_(
                        Article.published_at >= window_start,
                        Article.published_at.is_(None),
                    )
                )
                .order_by(Article.published_at.asc(), Article.id.asc())
                .limit(5000)
            )
        )
        for article in existing:
            vec = _vector_for(article, encoder, cfg, persist=False)
            _upsert_event_state(events, article, vec)

    # Exact-hash shortcuts across the working set + title index for hard matches.
    by_hash: dict[str, str] = {}
    by_title: dict[str, str] = {}
    report = ClusterReport(method=method)
    created = 0
    for article in articles:
        report.seen += 1
        stamp = article.published_at or article.fetched_at or utcnow()
        vec = _vector_for(article, encoder, cfg, persist=True)
        assigned = None
        title_key = normalize_ws(article.title or "").casefold()

        if article.content_hash and article.content_hash in by_hash:
            assigned = by_hash[article.content_hash]
        elif title_key and title_key in by_title:
            candidate = by_title[title_key]
            state = events.get(candidate)
            if state is None or state.last_published is None:
                assigned = candidate
            elif abs((stamp - state.last_published).total_seconds()) <= cfg.window_hours * 3600:
                assigned = candidate

        if assigned is None:
            best_id = None
            best_score = -1.0
            for state in events.values():
                if state.last_published is not None:
                    delta = abs((stamp - state.last_published).total_seconds())
                    if delta > cfg.window_hours * 3600:
                        continue
                # Score against the stable prototype (and the running mean).
                ref = state.prototype or state.centroid
                score = max(_cosine(vec, ref), _cosine(vec, state.centroid))
                if score > best_score:
                    best_score = score
                    best_id = state.event_id
            if best_id is not None and best_score >= threshold:
                assigned = best_id

        if assigned is None:
            assigned = _new_event_id()
            created += 1
            events[assigned] = _EventState(
                event_id=assigned,
                centroid=list(vec),
                prototype=list(vec),
                count=1,
                source_ids={article.source_id},
                last_published=stamp,
            )
        else:
            state = events.get(assigned)
            if state is None:
                events[assigned] = _EventState(
                    event_id=assigned,
                    centroid=list(vec),
                    prototype=list(vec),
                    count=1,
                    source_ids={article.source_id},
                    last_published=stamp,
                )
            else:
                _blend_centroid(state, vec)
                state.source_ids.add(article.source_id)
                if state.last_published is None or stamp > state.last_published:
                    state.last_published = stamp

        if article.content_hash:
            by_hash[article.content_hash] = assigned
        if title_key:
            by_title[title_key] = assigned
        article.event_id = assigned
        report.assigned += 1

    report.created = created
    session.commit()
    stats = event_stats(session)
    report.events = stats["events"]
    report.multi_source_events = stats["multi_source_events"]
    report.mean_sources = stats["mean_sources"]
    report.share_multi = stats["share_multi"]
    report.elapsed_seconds = time.perf_counter() - started
    return report


def event_stats(session: Session) -> dict:
    rows = session.execute(
        select(
            Article.event_id,
            func.count(func.distinct(Article.source_id)),
            func.count(),
        )
        .where(Article.event_id.is_not(None))
        .group_by(Article.event_id)
    ).all()
    if not rows:
        return {
            "events": 0,
            "multi_source_events": 0,
            "mean_sources": 0.0,
            "share_multi": 0.0,
            "articles_with_event": 0,
        }
    sizes = [int(sources) for _eid, sources, _n in rows]
    multi = sum(1 for size in sizes if size >= 2)
    return {
        "events": len(sizes),
        "multi_source_events": multi,
        "mean_sources": sum(sizes) / len(sizes),
        "share_multi": multi / len(sizes),
        "articles_with_event": sum(int(n) for _e, _s, n in rows),
    }


def event_source_counts(session: Session, event_ids: list[str]) -> dict[str, int]:
    if not event_ids:
        return {}
    rows = session.execute(
        select(Article.event_id, func.count(func.distinct(Article.source_id)))
        .where(Article.event_id.in_(event_ids))
        .group_by(Article.event_id)
    ).all()
    return {str(eid): int(count) for eid, count in rows}


def articles_for_event(session: Session, event_id: str) -> list[tuple[Article, Source]]:
    stmt = (
        select(Article, Source)
        .join(Source, Source.id == Article.source_id)
        .where(Article.event_id == event_id)
        .order_by(Article.published_at.desc(), Article.id.desc())
    )
    return list(session.execute(stmt).all())


def evaluate_pairs(
    path: Path,
    *,
    cfg: ClusterSettings | None = None,
) -> dict:
    """Score labeled pairs. Precision of «same» predictions matters most."""
    cfg = cfg or ClusterSettings()
    encoder = _build_encoder(cfg)
    threshold = cfg.threshold if encoder.name == "embedding" else cfg.threshold_lexical
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    tp = fp = tn = fn = 0
    for row in rows:
        a = cluster_text(row.get("a_title") or "", row.get("a_text") or "", text_chars=cfg.text_chars)
        b = cluster_text(row.get("b_title") or "", row.get("b_text") or "", text_chars=cfg.text_chars)
        score = _cosine(encoder.encode([a])[0], encoder.encode([b])[0])
        pred_same = score >= threshold
        truth = bool(row.get("same"))
        if pred_same and truth:
            tp += 1
        elif pred_same and not truth:
            fp += 1
        elif not pred_same and not truth:
            tn += 1
        else:
            fn += 1
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    return {
        "method": encoder.name,
        "threshold": threshold,
        "pairs": len(rows),
        "precision": precision,
        "recall": recall,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "summary": (
            f"склейка событий ({encoder.name}, порог {threshold}): "
            f"precision {precision * 100:.0f}%, recall {recall * 100:.0f}% "
            f"(tp {tp}, fp {fp}, tn {tn}, fn {fn})"
        ),
    }


# --- encoders -----------------------------------------------------------------


class _Encoder:
    name = "lexical"

    def encode(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


class _EmbeddingEncoder(_Encoder):
    name = "embedding"

    def __init__(self, model_name: str) -> None:
        from fast_parser.pipeline.ml_models import RubertCategoryEncoder

        self._encoder = RubertCategoryEncoder(model_name)

    def encode(self, texts: list[str]) -> list[list[float]]:
        vectors = self._encoder.embed(texts)
        return [list(map(float, row)) for row in vectors]


class _LexicalEncoder(_Encoder):
    name = "lexical"

    def __init__(self, dims: int = 2048) -> None:
        self.dims = dims

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [_lexical_vector(text, self.dims) for text in texts]


def _build_encoder(cfg: ClusterSettings) -> _Encoder:
    if cfg.use_embeddings:
        try:
            from fast_parser.pipeline.ml_models import ml_available

            if ml_available():
                return _EmbeddingEncoder(cfg.model)
        except Exception as exc:
            log.info("cluster: embeddings unavailable (%s), using lexical", exc)
    return _LexicalEncoder(cfg.hash_dims)


def _lexical_vector(text: str, dims: int) -> list[float]:
    vec = [0.0] * dims
    folded = (text or "").casefold()
    # Char n-grams 3..5
    compact = re.sub(r"\s+", " ", folded)
    for n in (3, 4, 5):
        for index in range(max(0, len(compact) - n + 1)):
            gram = compact[index : index + n]
            bucket = int(hashlib.md5(f"c{n}:{gram}".encode()).hexdigest(), 16) % dims
            vec[bucket] += 1.0
    for token in _WORD.findall(folded):
        bucket = int(hashlib.md5(f"w:{token}".encode()).hexdigest(), 16) % dims
        weight = 2.0 if token.isdigit() else 1.0
        vec[bucket] += weight
    for match in _CAPS.findall(text or ""):
        bucket = int(hashlib.md5(f"e:{match.casefold()}".encode()).hexdigest(), 16) % dims
        vec[bucket] += 3.0
    return _l2_normalize(vec)


def _vector_for(article: Article, encoder: _Encoder, cfg: ClusterSettings, *, persist: bool) -> list[float]:
    if article.embedding and encoder.name == "embedding":
        packed = _unpack(article.embedding)
        if packed:
            return packed
    text = cluster_text(article.title or "", article.text or article.summary or "", text_chars=cfg.text_chars)
    vec = encoder.encode([text])[0]
    if persist and encoder.name == "embedding":
        article.embedding = _pack(vec)
    return vec


def _pack(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *[float(x) for x in vector])


def _unpack(blob: bytes) -> list[float] | None:
    if not blob or len(blob) % 4:
        return None
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm <= 1e-12:
        return vector
    return [x / norm for x in vector]


def _blend_centroid(state: _EventState, vec: list[float]) -> None:
    n = state.count
    state.centroid = [(state.centroid[i] * n + vec[i]) / (n + 1) for i in range(len(vec))]
    state.count = n + 1


def _upsert_event_state(events: dict[str, _EventState], article: Article, vec: list[float]) -> None:
    eid = article.event_id
    if not eid:
        return
    stamp = article.published_at or article.fetched_at
    state = events.get(eid)
    if state is None:
        events[eid] = _EventState(
            event_id=eid,
            centroid=list(vec),
            prototype=list(vec),
            count=1,
            source_ids={article.source_id},
            last_published=stamp,
        )
    else:
        _blend_centroid(state, vec)
        state.source_ids.add(article.source_id)
        if stamp and (state.last_published is None or stamp > state.last_published):
            state.last_published = stamp


def _new_event_id() -> str:
    return uuid.uuid4().hex[:16]


def _as_utc(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
