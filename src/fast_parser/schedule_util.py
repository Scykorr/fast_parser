"""Parse user intervals and keep schedule state in the database."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, ScheduleState
from fast_parser.timeutil import utcnow

_EVERY = re.compile(
    r"^\s*(?:(?P<days>\d+)\s*d)?\s*(?:(?P<hours>\d+)\s*h)?\s*(?:(?P<minutes>\d+)\s*m)?\s*(?:(?P<seconds>\d+)\s*s)?\s*$",
    re.IGNORECASE,
)


def parse_every(value: str | int | None, *, default_seconds: int = 7200) -> tuple[str, int]:
    """Return (canonical label, seconds). Accepts ``30m``, ``2h``, ``1d``, ``90``."""
    if value is None or value == "":
        return _label(default_seconds), default_seconds
    if isinstance(value, int):
        if value < 1:
            raise ValueError("Интервал должен быть не меньше 1 секунды")
        return _label(value), value
    text = str(value).strip().lower()
    if text.isdigit():
        seconds = int(text)
        if seconds < 1:
            raise ValueError("Интервал должен быть не меньше 1 секунды")
        return _label(seconds), seconds
    match = _EVERY.match(text.replace(" ", ""))
    if not match or not any(match.groupdict().values()):
        raise ValueError("Интервал: 30m, 2h, 1d или число секунд")
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if total < 1:
        raise ValueError("Интервал должен быть не меньше 1 секунды")
    return _label(total), total


def _label(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def parse_since(value: str | date | None) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    return date.fromisoformat(text[:10])


def since_datetime(day: date | None) -> datetime | None:
    if day is None:
        return None
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def database_is_empty(session: Session) -> bool:
    from sqlalchemy import func

    return int(session.scalar(select(func.count()).select_from(Article)) or 0) == 0


def get_schedule_state(session: Session) -> ScheduleState:
    state = session.get(ScheduleState, 1)
    if state is None:
        state = ScheduleState(id=1)
        session.add(state)
        session.commit()
        session.refresh(state)
    return state


def apply_schedule_defaults(session: Session, settings) -> ScheduleState:
    """Fill empty DB fields from settings.yaml once."""
    state = get_schedule_state(session)
    changed = False
    schedule = getattr(settings, "schedule", None)
    collector = getattr(settings, "collector", None)
    if schedule is not None:
        if not state.every or state.every_seconds in (0, None):
            label, seconds = parse_every(getattr(schedule, "every", None) or "2h")
            state.every = label
            state.every_seconds = seconds
            changed = True
        if getattr(schedule, "export_rag", False) and not state.export_rag:
            state.export_rag = True
            changed = True
        path = getattr(schedule, "export_rag_path", None)
        if path:
            state.export_rag_path = str(path)
            changed = True
        if getattr(schedule, "enabled", False) and not state.enabled:
            state.enabled = True
            changed = True
        if getattr(schedule, "digest_enabled", False) and not state.digest_enabled:
            state.digest_enabled = True
            changed = True
        digest_at = getattr(schedule, "digest_at", None)
        if digest_at and not state.digest_at:
            state.digest_at = str(digest_at)
            changed = True
        digest_format = getattr(schedule, "digest_format", None)
        if digest_format and state.digest_format in (None, "", "md"):
            state.digest_format = str(digest_format)
            changed = True
        digest_dir = getattr(schedule, "digest_dir", None)
        if digest_dir and state.digest_dir in (None, "", "data/digests"):
            state.digest_dir = str(digest_dir)
            changed = True
    if collector is not None and state.since_date is None:
        since = getattr(collector, "since", None)
        if since:
            state.since_date = str(since)[:10]
            changed = True
    if changed:
        session.commit()
    return state


def mark_run_started(state: ScheduleState) -> None:
    state.running = True
    state.last_status = "running"
    state.last_error = None


def mark_run_finished(state: ScheduleState, *, ok: bool, error: str | None = None) -> None:
    now = utcnow()
    state.running = False
    state.last_run_at = now
    state.last_status = "ok" if ok else "error"
    state.last_error = error
    seconds = max(int(state.every_seconds or 7200), 1)
    state.next_run_at = now + timedelta(seconds=seconds)


def resolve_since(
    *,
    session: Session,
    settings,
    since_arg: str | date | None,
    interactive: bool = False,
) -> date | None:
    """Pick the start date. Empty DB without a date is refused (or asked)."""
    if since_arg not in (None, ""):
        return parse_since(since_arg)
    state = apply_schedule_defaults(session, settings)
    if state.since_date:
        return parse_since(state.since_date)
    configured = getattr(getattr(settings, "collector", None), "since", None)
    if configured:
        return parse_since(configured)
    if not database_is_empty(session):
        return None
    # Nothing to fetch yet (empty catalog / no feeds) — no date needed.
    if not _has_collectable_sources(session, settings):
        return None
    if interactive:
        try:
            answer = input(
                "База пуста. С какой даты загружать новости? YYYY-MM-DD "
                "(RSS отдаёт только последние N записей): "
            ).strip()
        except EOFError as exc:
            raise ValueError(
                "Укажите дату начала: fast-parser collect --since YYYY-MM-DD "
                "или collector.since в config/settings.yaml"
            ) from exc
        if not answer:
            raise ValueError(
                "Укажите дату начала: fast-parser collect --since YYYY-MM-DD "
                "или collector.since в config/settings.yaml"
            )
        day = parse_since(answer)
        state.since_date = day.isoformat()
        session.commit()
        return day
    raise ValueError(
        "База пуста: укажите --since YYYY-MM-DD или collector.since в config/settings.yaml. "
        "RSS отдаёт только последние N записей ленты, полной истории у источника нет."
    )


def lock_path(settings) -> Path:
    schedule = getattr(settings, "schedule", None)
    raw = getattr(schedule, "lock_file", None) if schedule else None
    path = Path(raw or "data/collect.lock")
    if not path.is_absolute():
        base = Path(settings.config_path).resolve().parent.parent
        path = base / path
    return path


def _has_collectable_sources(session: Session, settings) -> bool:
    from fast_parser.models import Source
    from fast_parser.storage import enabled_feeds

    if enabled_feeds(session):
        return True
    telegram_on = getattr(getattr(settings, "telegram", None), "enabled", False)
    vk_on = getattr(getattr(settings, "vk", None), "enabled", False)
    if not telegram_on and not vk_on:
        return False
    for source in session.scalars(select(Source)):
        if telegram_on and source.telegram_username and (source.telegram_check or "") == "ok":
            return True
        if vk_on and (source.vk_screen_name or source.vk_group_id) and (source.vk_check or "") == "ok":
            return True
    return False
