"""Risk of an unreliable story. This is not a verdict and nothing is deleted.

The score is a sum of local signals. Embeddings are not used by default.
A local LLM is not called unless pipeline.llm.enabled is on and
pipeline.risk.use_llm is true — both stay off unless the operator turns them on.

Single-source media and authority posts do not get a reprint penalty: a fresh
regional story often has no duplicates yet. Clickbait words are matched as
whole words so «досрочно» does not look like «срочно».
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.textutil import normalize_ws

POSSIBLE = "possible"
OK = "ok"
# Kept for older imports/tests; live code reads pipeline.risk.threshold.
THRESHOLD = 0.45

_HARD_CLICKBAIT = ("вы не поверите", "сенсация")
_SOFT_CLICKBAIT = ("шок", "срочно", "скандал", "бомба")
_DENIAL_WORDS = ("фейк",)
_DENIAL_STEM = re.compile(r"(?<!\w)опроверж", re.IGNORECASE)
_DENIAL_PHRASES = ("не соответствует действительности", "это ложь")


@dataclass
class RiskWeights:
    """Tunable weights. Defaults aim for few false marks on state-media RSS."""

    threshold: float = 0.45
    clickbait_hard: float = 0.5
    clickbait_title: float = 0.45
    clickbait_body: float = 0.2
    denial: float = 0.5
    exclaims: float = 0.15
    single_untrusted: float = 0.1
    telegram_non_media: float = 0.2
    multi_source: float = -0.2
    official: float = -0.15
    authority: float = -0.15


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


def default_weights() -> RiskWeights:
    return RiskWeights()


def weights_from_settings(settings) -> RiskWeights:
    risk = getattr(getattr(settings, "pipeline", None), "risk", None)
    if risk is None:
        return default_weights()
    return RiskWeights(
        threshold=float(risk.threshold),
        clickbait_hard=float(risk.clickbait_hard),
        clickbait_title=float(risk.clickbait_title),
        clickbait_body=float(risk.clickbait_body),
        denial=float(risk.denial),
        exclaims=float(risk.exclaims),
        single_untrusted=float(risk.single_untrusted),
        telegram_non_media=float(risk.telegram_non_media),
        multi_source=float(risk.multi_source),
        official=float(risk.official),
        authority=float(risk.authority),
    )


def assess(
    *,
    title: str,
    text: str,
    source_count: int,
    official: bool,
    role: str | None,
    origin: str | None,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
) -> Risk:
    cfg = weights or default_weights()
    cut = cfg.threshold if threshold is None else float(threshold)
    score = 0.0
    reasons: list[str] = []
    title_l = (title or "").casefold()
    body_l = (text or "").casefold()
    blob = f"{title_l}\n{body_l}"

    hard = [word for word in _HARD_CLICKBAIT if _whole_word(blob, word)]
    soft_title = [word for word in _SOFT_CLICKBAIT if _whole_word(title_l, word)]
    soft_any = [word for word in _SOFT_CLICKBAIT if _whole_word(blob, word)]
    soft_body = [word for word in soft_any if word not in soft_title]
    if hard:
        score += cfg.clickbait_hard
        reasons.append("кликбейт: " + ", ".join(hard))
    if soft_title:
        score += cfg.clickbait_title
        reasons.append("кликбейт в заголовке: " + ", ".join(soft_title))
    elif soft_body:
        score += cfg.clickbait_body
        reasons.append("кликбейт в тексте: " + ", ".join(soft_body))

    if blob.count("!") >= 3:
        score += cfg.exclaims
        reasons.append("много восклицательных знаков")

    if _has_denial(blob):
        score += cfg.denial
        reasons.append("в тексте есть «фейк» или опровержение")

    # Reprints: media/authority never get a lone-source bump. Fresh regional
    # stories usually have no duplicates yet.
    trusted = role in {"media", "authority"}
    if source_count <= 1 and not trusted and origin == "telegram":
        score += cfg.single_untrusted
        reasons.append("один источник вне СМИ")
    elif source_count >= 3:
        score += cfg.multi_source
        reasons.append(f"тот же текст у {source_count} источников")

    if official:
        score += cfg.official
        reasons.append("в группе есть официальный источник")
    if role == "authority":
        score += cfg.authority
        reasons.append("сообщение органа власти")
    if origin == "telegram" and role != "media":
        score += cfg.telegram_non_media
        reasons.append("телеграм без роли СМИ")

    score = max(0.0, min(1.0, round(score, 2)))
    label = POSSIBLE if score >= cut else OK
    if not reasons:
        reasons.append("явных сигналов нет")
    return Risk(score=score, label=label, reasons=reasons)


def refresh_risk(
    session: Session,
    *,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
) -> int:
    """Rewrite fake_score for every stored article. Rows are kept either way."""
    cfg = weights or default_weights()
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
        official = any(
            (sources.get(item.source_id) and sources[item.source_id].role) == "authority"
            for item in cluster
        )
        own = sources.get(article.source_id)
        risk = assess(
            title=article.title or "",
            text=article.text or "",
            source_count=len(source_ids),
            official=official,
            role=own.role if own else None,
            origin=article.content_origin,
            weights=cfg,
            threshold=threshold,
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


def evaluate_risk_file(
    path: Path,
    *,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
) -> str:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    if not rows:
        return "Оценка риска: файл пуст"
    metrics = score_risk_labels(rows, weights=weights, threshold=threshold)
    return (
        f"Оценка риска на {metrics['total']} размеченных примерах: "
        f"совпало {metrics['hit']} из {metrics['total']} ({metrics['accuracy'] * 100:.0f}%), "
        f"precision {metrics['precision'] * 100:.0f}%, recall {metrics['recall'] * 100:.0f}%, "
        f"помечено «возможно фейк» {metrics['flagged']}. "
        "Набор собран вручную, это не доля фейков в ленте."
    )


def score_risk_labels(
    rows: list[dict],
    *,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
) -> dict:
    hit = 0
    flagged = 0
    tp = fp = fn = 0
    for row in rows:
        risk = assess(
            title=row.get("title") or "",
            text=row.get("text") or "",
            source_count=int(row.get("sources") or 1),
            official=bool(row.get("official")),
            role=row.get("role"),
            origin=row.get("origin") or "rss",
            weights=weights,
            threshold=threshold,
        )
        expected = row.get("risk") or OK
        if risk.label == expected:
            hit += 1
        if risk.label == POSSIBLE:
            flagged += 1
        if risk.label == POSSIBLE and expected == POSSIBLE:
            tp += 1
        elif risk.label == POSSIBLE and expected != POSSIBLE:
            fp += 1
        elif risk.label != POSSIBLE and expected == POSSIBLE:
            fn += 1
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    total = len(rows)
    return {
        "total": total,
        "hit": hit,
        "flagged": flagged,
        "accuracy": hit / total if total else 0.0,
        "precision": precision,
        "recall": recall,
        "tp": tp,
        "fp": fp,
        "fn": fn,
    }


def _whole_word(blob: str, word: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", blob, flags=re.IGNORECASE) is not None


def _has_denial(blob: str) -> bool:
    if any(_whole_word(blob, word) for word in _DENIAL_WORDS):
        return True
    if _DENIAL_STEM.search(blob):
        return True
    return any(phrase in blob for phrase in _DENIAL_PHRASES)
