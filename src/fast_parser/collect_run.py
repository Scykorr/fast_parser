"""One collect pass: since-date, lock, process only new, optional export-rag."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqlalchemy import func, select

from fast_parser.config import AppSettings
from fast_parser.lockfile import CollectLock
from fast_parser.schedule_util import (
    apply_schedule_defaults,
    get_schedule_state,
    lock_path,
    mark_run_finished,
    mark_run_started,
    parse_since,
    resolve_since,
    since_datetime,
)
from fast_parser.service import RunStats, open_session, run_once

log = logging.getLogger(__name__)


@dataclass
class CollectReport:
    stats: RunStats
    since: date | None = None
    skipped_before_since: int = 0
    export_chunks: int = 0


def collect(
    settings: AppSettings,
    *,
    since: str | date | None = None,
    interactive: bool = False,
    use_lock: bool = True,
    process: bool = True,
    export_rag: bool | None = None,
    track_progress: bool = False,
) -> CollectReport:
    """Incremental collect from checkpoints, with an optional date floor."""
    session = open_session(settings)
    try:
        day = resolve_since(
            session=session,
            settings=settings,
            since_arg=since,
            interactive=interactive,
        )
        state = apply_schedule_defaults(session, settings)
        if day is not None and state.since_date is None:
            state.since_date = day.isoformat()
            session.commit()
    finally:
        session.close()

    lock = CollectLock(lock_path(settings)) if use_lock else None
    if lock is not None and not lock.acquire():
        raise RuntimeError(f"Сбор уже идёт (лок {lock.path})")

    if track_progress:
        from fast_parser.collect_progress import begin_progress, is_running, update_progress

        if not is_running():
            begin_progress(message="Сбор…")
        update_progress(stage="feeds", message="Сбор лент…")

    session = open_session(settings)
    try:
        state = get_schedule_state(session)
        mark_run_started(state)
        session.commit()
    finally:
        session.close()

    try:
        stats = run_once(settings, since=day, process=process, track_progress=track_progress)
        chunks = 0
        do_export = state_export_rag(settings, export_rag)
        if do_export:
            if track_progress:
                from fast_parser.collect_progress import update_progress

                update_progress(stage="export", current_source="", message="Экспорт RAG…")
            chunks = _export_rag(settings)
        session = open_session(settings)
        try:
            state = get_schedule_state(session)
            mark_run_finished(state, ok=True)
            session.commit()
        finally:
            session.close()
        return CollectReport(stats=stats, since=day, export_chunks=chunks)
    except Exception as exc:
        session = open_session(settings)
        try:
            state = get_schedule_state(session)
            mark_run_finished(state, ok=False, error=str(exc))
            session.commit()
        finally:
            session.close()
        raise
    finally:
        if lock is not None:
            lock.release()


def state_export_rag(settings: AppSettings, override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    session = open_session(settings)
    try:
        state = apply_schedule_defaults(session, settings)
        return bool(state.export_rag)
    finally:
        session.close()


def _export_rag(settings: AppSettings) -> int:
    from fast_parser.rag import export_rag
    from fast_parser.search_filters import ArticleFilters

    session = open_session(settings)
    try:
        state = get_schedule_state(session)
        out = Path(state.export_rag_path or "data/rag/chunks.jsonl")
        if not out.is_absolute():
            out = Path(settings.config_path).resolve().parent.parent / out
        report = export_rag(
            session,
            out=out,
            filters=ArticleFilters(has_fulltext=True, limit=10**9),
            incremental=True,
        )
        log.info("export-rag: %s chunks → %s", report.chunks, out)
        return report.chunks
    finally:
        session.close()


def run_schedule_loop(
    settings: AppSettings,
    *,
    every: str | None = None,
    once: bool = False,
) -> int:
    """Long-lived schedule. Stops on Ctrl+C. Overlap blocked by the lock."""
    import time

    from fast_parser.schedule_util import parse_every

    session = open_session(settings)
    try:
        state = apply_schedule_defaults(session, settings)
        if every:
            label, seconds = parse_every(every)
            state.every = label
            state.every_seconds = seconds
        state.enabled = True
        session.commit()
        label = state.every
        seconds = max(int(state.every_seconds or 7200), 1)
        since = state.since_date
    finally:
        session.close()

    print(f"Расписание каждые {label} ({seconds} с). Остановка: Ctrl+C.")
    if since:
        print(f"Дата начала (пол для первой загрузки): {since}")
    print("RSS отдаёт только последние N записей; догон идёт с checkpoint источника.")

    while True:
        started = time.monotonic()
        try:
            report = collect(settings, since=since, interactive=False, use_lock=True)
            from fast_parser.cli import format_run

            print(format_run(report.stats))
            if report.since:
                print(f"  since {report.since.isoformat()}")
            if report.export_chunks:
                print(f"  export-rag чанков: {report.export_chunks}")
        except RuntimeError as exc:
            print(str(exc))
        except Exception:
            log.exception("прогон по расписанию завершился с ошибкой")
        try:
            from fast_parser.digest import maybe_run_scheduled_digests

            for path in maybe_run_scheduled_digests(settings):
                print(f"  digest: {path}")
        except Exception:
            log.exception("автосводка завершилась с ошибкой")
        if once:
            return 0
        remaining = seconds - (time.monotonic() - started)
        if remaining > 0:
            try:
                time.sleep(remaining)
            except KeyboardInterrupt:
                print("\nОстановлено")
                return 130
