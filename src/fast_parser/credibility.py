"""Risk of an unreliable story. This is not a verdict and nothing is deleted.

The score is a sum of local signals. Embeddings are not used: the vector
column is still empty. A local LLM is not called unless pipeline.llm.enabled
is turned on, and even then only when pipeline.risk_llm is true. Both are off
by default.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.textutil import normalize_ws

POSSIBLE = "possible"
OK = "ok"
THRESHOLD = 0.55

_CLICKBAIT = ("шок", "сенсация", "срочно", "вы не поверите", "скандал", "бомба")
_DENIAL = ("фейк", "опроверг", "не соответствует действительности", "это ложь")


@dataclass
class Risk:
    score: float
    label: str
    reasons: list[str] = field(default_factory=list)
    related_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "score": self.score,
            "label": self.label,
            "reasons": list(self.reasons),
            "related_ids": list(self.related_ids),
        }


def assess(
    *,
    title: str,
    text: str,
    source_count: int,
    official: bool,
    role: str | None,
    origin: str | None,
) -> Risk:
    score = 0.2
    reasons: list[str] = []
    blob = f"{title}\n{text}".casefold()
    clicks = [word for word in _CLICKBAIT if word in blob]
    if clicks:
        score += 0.25
        reasons.append("кликбейт: " + ", ".join(clicks))
    if blob.count("!") >= 3:
        score += 0.1
        reasons.append("много восклицательных знаков")
    if any(word in blob for word in _DENIAL):
        score += 0.3
        reasons.append("в тексте есть «фейк» или опровержение")
    if source_count >= 3:
        score -= 0.25
        reasons.append(f"тот же текст у {source_count} источников")
    elif source_count <= 1:
        score += 0.2
        reasons.append("пока один источник")
    if official:
        score -= 0.2
        reasons.append("в группе есть официальный источник")
    if role == "authority":
        score -= 0.1
        reasons.append("сообщение органа власти")
    if origin == "telegram" and role != "media":
        score += 0.15
        reasons.append("телеграм без роли СМИ")
    score = max(0.0, min(1.0, round(score, 2)))
    label = POSSIBLE if score >= THRESHOLD else OK
    if not reasons:
        reasons.append("явных сигналов нет")
    return Risk(score=score, label=label, reasons=reasons)


def refresh_risk(session: Session) -> int:
    """Rewrite fake_score for every stored article. Rows are kept either way."""
    articles = list(session.scalars(select(Article)))
    sources = {source.id: source for source in session.scalars(select(Source))}
    by_hash: dict[str, list[Article]] = defaultdict(list)
    by_title: dict[str, list[Article]] = defaultdict(list)
    for article in articles:
        if article.content_hash:
            by_hash[article.content_hash].append(article)
        key = normalize_ws(article.title or "").casefold()
        if key:
            by_title[key].append(article)
    changed = 0
    for article in articles:
        group = by_hash.get(article.content_hash) or []
        titled = by_title.get(normalize_ws(article.title or "").casefold()) or []
        cluster = group if len(group) >= len(titled) else titled
        if not cluster:
            cluster = [article]
        source_ids = {item.source_id for item in cluster}
        official = any((sources.get(item.source_id) and sources[item.source_id].role) == "authority" for item in cluster)
        own = sources.get(article.source_id)
        risk = assess(
            title=article.title or "",
            text=article.text or "",
            source_count=len(source_ids),
            official=official,
            role=own.role if own else None,
            origin=article.content_origin,
        )
        risk.related_ids = [item.id for item in cluster if item.id != article.id][:8]
        if article.fake_score != risk.score or article.fake_label != risk.label:
            changed += 1
        article.fake_score = risk.score
        article.fake_label = risk.label
        extra = dict(article.extra or {})
        extra["risk"] = risk.as_dict()
        article.extra = extra
    session.commit()
    return changed


def evaluate_risk_file(path: Path) -> str:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    if not rows:
        return "Оценка риска: файл пуст"
    hit = 0
    flagged = 0
    for row in rows:
        risk = assess(
            title=row.get("title") or "",
            text=row.get("text") or "",
            source_count=int(row.get("sources") or 1),
            official=bool(row.get("official")),
            role=row.get("role"),
            origin=row.get("origin") or "rss",
        )
        expected = row.get("risk") or OK
        if risk.label == expected:
            hit += 1
        if risk.label == POSSIBLE:
            flagged += 1
    return (
        f"Оценка риска на {len(rows)} размеченных примерах: "
        f"совпало {hit} из {len(rows)} ({hit / len(rows) * 100:.0f}%), "
        f"помечено «возможно фейк» {flagged}. "
        "Набор маленький и собран вручную, это не доля фейков в ленте."
    )
