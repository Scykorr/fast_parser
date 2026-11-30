"""Risk of an unreliable story. Nothing is deleted — only soft marks.

Two levels:
- ``possible`` — «возможно фейк» (high)
- ``review`` — «требует проверки» (medium, below the high cut)

Single-source regional media and authority posts are not penalised for lack
of reprints. Clickbait and rumour cues use whole-word / phrase matches so
«досрочно» does not look like «срочно».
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
REVIEW = "review"
OK = "ok"
# Kept for older imports; live cuts come from RiskWeights.
THRESHOLD = 0.45
THRESHOLD_REVIEW = 0.22

_HARD_CLICKBAIT = ("вы не поверите", "сенсация")
_SOFT_CLICKBAIT = ("шок", "срочно", "скандал", "бомба")
_DENIAL_WORDS = ("фейк",)
_DENIAL_STEM = re.compile(r"(?<!\w)опроверж", re.IGNORECASE)
_DENIAL_PHRASES = ("не соответствует действительности", "это ложь")
_RUMOR_PHRASES = (
    "источники сообщают",
    "по непроверенным данным",
    "по предварительным данным",
    "инсайд",
    "по данным источников",
    "близкий к",
    "анонимный источник",
)
_CONTRADICT_PHRASES = (
    "вопреки официальным",
    "власти отрицают",
    "официально опроверг",
    "не подтверждается официально",
)
_EMOTION = (
    "ужас",
    "катастрофа",
    "предатели",
    "разоблачен",
    "разоблачён",
    "шок-контент",
    "вброс",
)


@dataclass
class RiskWeights:
    """Tunable weights. Defaults favour recall of injections at the review cut."""

    threshold: float = 0.45
    threshold_review: float = 0.22
    clickbait_hard: float = 0.5
    clickbait_title: float = 0.45
    clickbait_body: float = 0.2
    denial: float = 0.5
    rumor: float = 0.3
    contradict: float = 0.28
    anonymous_cluster: float = 0.35
    emotion: float = 0.12
    caps: float = 0.18
    exclaims: float = 0.12
    single_untrusted: float = 0.08
    telegram_non_media: float = 0.1
    multi_source: float = -0.15
    multi_source_trusted: float = -0.2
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
        threshold_review=float(getattr(risk, "threshold_review", THRESHOLD_REVIEW)),
        clickbait_hard=float(risk.clickbait_hard),
        clickbait_title=float(risk.clickbait_title),
        clickbait_body=float(risk.clickbait_body),
        denial=float(risk.denial),
        rumor=float(getattr(risk, "rumor", 0.3)),
        contradict=float(getattr(risk, "contradict", 0.28)),
        anonymous_cluster=float(getattr(risk, "anonymous_cluster", 0.35)),
        emotion=float(getattr(risk, "emotion", 0.12)),
        caps=float(getattr(risk, "caps", 0.18)),
        exclaims=float(risk.exclaims),
        single_untrusted=float(risk.single_untrusted),
        telegram_non_media=float(risk.telegram_non_media),
        multi_source=float(risk.multi_source),
        multi_source_trusted=float(getattr(risk, "multi_source_trusted", -0.2)),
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
    threshold_review: float | None = None,
    telegram_untrusted_count: int = 0,
) -> Risk:
    cfg = weights or default_weights()
    high = cfg.threshold if threshold is None else float(threshold)
    mid = cfg.threshold_review if threshold_review is None else float(threshold_review)
    score = 0.0
    reasons: list[str] = []
    title_l = (title or "").casefold()
    body_l = (text or "").casefold()
    blob = f"{title_l}\n{body_l}"
    raw_title = title or ""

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

    rumors = [phrase for phrase in _RUMOR_PHRASES if phrase in blob]
    if rumors:
        score += cfg.rumor
        reasons.append("без ссылки на источник: " + ", ".join(rumors[:3]))

    contradicts = [phrase for phrase in _CONTRADICT_PHRASES if phrase in blob]
    if contradicts or _has_denial(blob):
        score += cfg.denial if _has_denial(blob) else cfg.contradict
        if _has_denial(blob):
            reasons.append("в тексте есть «фейк» или опровержение")
        if contradicts:
            reasons.append("противоречие официальным: " + ", ".join(contradicts[:2]))

    emotions = [word for word in _EMOTION if _whole_word(blob, word)]
    caps = _heavy_caps(raw_title)
    bangs = blob.count("!") >= 3
    if emotions:
        score += cfg.emotion
        reasons.append("эмоциональная лексика: " + ", ".join(emotions[:3]))
    if caps:
        score += cfg.caps
        reasons.append("много заглавных в заголовке")
    if bangs:
        score += cfg.exclaims
        reasons.append("много восклицательных знаков")

    # Cluster of anonymous/public Telegram or VK channels without official confirmation.
    if telegram_untrusted_count >= 2 and not official:
        score += cfg.anonymous_cluster
        reasons.append(
            f"та же новость в {telegram_untrusted_count} анонимных/public Telegram/VK, без официального подтверждения"
        )

    trusted = role in {"media", "authority"}
    # Fresh single regional/media stories: no lone-source penalty.
    if source_count <= 1 and not trusted and origin in {"telegram", "vk"}:
        score += cfg.single_untrusted
        reasons.append("один источник вне СМИ")
    elif source_count >= 3 and official:
        score += cfg.multi_source_trusted
        reasons.append(f"тот же текст у {source_count} источников, есть официальный")
    elif source_count >= 3 and trusted:
        score += cfg.multi_source
        reasons.append(f"тот же текст у {source_count} источников")

    if official:
        score += cfg.official
        reasons.append("в группе есть официальный источник")
    if role == "authority":
        score += cfg.authority
        reasons.append("сообщение органа власти")
    if origin in {"telegram", "vk"} and role != "media":
        score += cfg.telegram_non_media
        reasons.append("телеграм/VK без роли СМИ" if origin == "vk" else "телеграм без роли СМИ")

    score = max(0.0, min(1.0, round(score, 2)))
    if score >= high:
        label = POSSIBLE
    elif score >= mid:
        label = REVIEW
    else:
        label = OK
    if not reasons:
        reasons.append("явных сигналов нет")
    return Risk(score=score, label=label, reasons=reasons)


def refresh_risk(
    session: Session,
    *,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
    threshold_review: float | None = None,
    only_unscored: bool = False,
    article_ids: list[int] | None = None,
) -> int:
    """Rewrite fake_score / fake_label. Rows stay. Optionally only unscored rows."""
    cfg = weights or default_weights()
    all_articles = list(session.scalars(select(Article)))
    sources = {source.id: source for source in session.scalars(select(Source))}
    by_hash: dict[str, list[Article]] = defaultdict(list)
    by_title: dict[str, list[Article]] = defaultdict(list)
    by_event: dict[str, list[Article]] = defaultdict(list)
    for article in all_articles:
        if article.content_hash:
            by_hash[article.content_hash].append(article)
        key = normalize_ws(article.title or "").casefold()
        if key:
            by_title[key].append(article)
        if article.event_id:
            by_event[article.event_id].append(article)
    wanted = set(article_ids) if article_ids is not None else None
    articles = [
        article
        for article in all_articles
        if (wanted is None or article.id in wanted)
        and (not only_unscored or article.fake_score is None or article.fake_label is None)
    ]
    changed = 0
    for article in articles:
        event_group = by_event.get(article.event_id or "") or []
        group = by_hash.get(article.content_hash) or []
        titled = by_title.get(normalize_ws(article.title or "").casefold()) or []
        cluster = event_group or (group if len(group) >= len(titled) else titled)
        if not cluster:
            cluster = [article]
        source_ids = {item.source_id for item in cluster}
        official = any(
            (sources.get(item.source_id) and sources[item.source_id].role) == "authority"
            for item in cluster
        )
        telegram_untrusted = {
            item.source_id
            for item in cluster
            if (item.content_origin in {"telegram", "vk"})
            and ((sources.get(item.source_id).role if sources.get(item.source_id) else None) == "public")
        }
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
            threshold_review=threshold_review,
            telegram_untrusted_count=len(telegram_untrusted),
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
    threshold_review: float | None = None,
) -> str:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    if not rows:
        return "Оценка риска: файл пуст"
    metrics = score_risk_labels(
        rows,
        weights=weights,
        threshold=threshold,
        threshold_review=threshold_review,
    )
    return (
        f"Оценка риска на {metrics['total']} размеченных примерах: "
        f"точный label {metrics['hit']} из {metrics['total']} ({metrics['accuracy'] * 100:.0f}%), "
        f"высокий уровень precision {metrics['high_precision'] * 100:.0f}%, "
        f"recall «требует проверки+» {metrics['review_recall'] * 100:.0f}%, "
        f"possible {metrics['flagged_possible']}, review {metrics['flagged_review']}. "
        "Набор собран вручную, это не доля фейков в ленте."
    )


def score_risk_labels(
    rows: list[dict],
    *,
    weights: RiskWeights | None = None,
    threshold: float | None = None,
    threshold_review: float | None = None,
) -> dict:
    hit = 0
    flagged_possible = 0
    flagged_review = 0
    high_tp = high_fp = 0
    review_tp = review_fn = 0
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
            threshold_review=threshold_review,
            telegram_untrusted_count=int(row.get("telegram_untrusted") or 0),
        )
        expected = row.get("risk") or OK
        if risk.label == expected:
            hit += 1
        if risk.label == POSSIBLE:
            flagged_possible += 1
        elif risk.label == REVIEW:
            flagged_review += 1

        # High-level precision: predicted possible should be labeled possible.
        if risk.label == POSSIBLE:
            if expected == POSSIBLE:
                high_tp += 1
            else:
                high_fp += 1

        # Review-or-above recall for anything that is not a clean ok.
        expected_bad = expected in {POSSIBLE, REVIEW}
        predicted_bad = risk.label in {POSSIBLE, REVIEW}
        if expected_bad and predicted_bad:
            review_tp += 1
        elif expected_bad and not predicted_bad:
            review_fn += 1

    high_precision = high_tp / (high_tp + high_fp) if (high_tp + high_fp) else 1.0
    review_recall = review_tp / (review_tp + review_fn) if (review_tp + review_fn) else 1.0
    total = len(rows)
    return {
        "total": total,
        "hit": hit,
        "flagged": flagged_possible + flagged_review,
        "flagged_possible": flagged_possible,
        "flagged_review": flagged_review,
        "accuracy": hit / total if total else 0.0,
        "precision": high_precision,
        "high_precision": high_precision,
        "recall": review_recall,
        "review_recall": review_recall,
        "tp": high_tp,
        "fp": high_fp,
        "fn": review_fn,
    }


def _whole_word(blob: str, word: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", blob, flags=re.IGNORECASE) is not None


def _has_denial(blob: str) -> bool:
    if any(_whole_word(blob, word) for word in _DENIAL_WORDS):
        return True
    if _DENIAL_STEM.search(blob):
        return True
    return any(phrase in blob for phrase in _DENIAL_PHRASES)


def _heavy_caps(title: str) -> bool:
    letters = [ch for ch in title if ch.isalpha()]
    if len(letters) < 8:
        return False
    upper = sum(1 for ch in letters if ch.isupper())
    return upper / len(letters) >= 0.6
