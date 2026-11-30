"""Hints when stored articles have no sentiment yet."""

from __future__ import annotations

import logging
import sys

from sqlalchemy.orm import Session

# Kept for older call sites / tests that import the constant.
SENTIMENT_HINT = (
    'Тональность не посчитана: установите ML в этом окружении '
    '(fast-parser setup-ml --cpu --yes) и выполните fast-parser process'
)


def count_without_sentiment(session: Session) -> int:
    from sqlalchemy import func, select

    from fast_parser.models import Article

    return int(
        session.scalar(select(func.count()).select_from(Article).where(Article.sentiment.is_(None))) or 0
    )


def sentiment_uncomputed(session: Session) -> bool:
    """True when no stored article has a sentiment label (empty DB counts as missing)."""
    from sqlalchemy import func, select

    from fast_parser.models import Article

    labelled = session.scalar(
        select(func.count()).select_from(Article).where(Article.sentiment.is_not(None))
    )
    return not labelled


def sentiment_hint_text(session: Session | None = None) -> str:
    from fast_parser.ml_setup import ml_packages_installed

    missing = count_without_sentiment(session) if session is not None else None
    if not ml_packages_installed():
        suffix = f" ({missing} статей без метки)" if missing else ""
        return (
            f"Тональность не посчитана{suffix}: пакеты ML не установлены "
            f"в этом окружении ({sys.executable}). "
            "Команда: fast-parser setup-ml --cpu --yes"
        )
    if missing and missing > 0:
        return (
            f"Пакеты ML есть, но тональность не посчитана у {missing} статей. "
            "Запустите: fast-parser process"
        )
    if session is not None and sentiment_uncomputed(session):
        return (
            "Пакеты ML есть, но тональность ещё не считалась. "
            "Запустите: fast-parser process"
        )
    return SENTIMENT_HINT


def warn_if_sentiment_uncomputed(session: Session) -> None:
    from sqlalchemy import func, select

    from fast_parser.models import Article

    total = int(session.scalar(select(func.count()).select_from(Article)) or 0)
    if total == 0:
        return
    if count_without_sentiment(session) == 0:
        return
    logging.getLogger(__name__).warning(sentiment_hint_text(session))
