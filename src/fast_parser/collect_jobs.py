"""Background web collect with shared progress (uses CollectLock)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from fast_parser.collect_progress import (
    CollectProgress,
    begin_progress,
    finish_progress,
    get_progress,
    is_running,
    update_progress,
)
from fast_parser.config import AppSettings
from fast_parser.lockfile import CollectLock
from fast_parser.schedule_util import lock_path

log = logging.getLogger(__name__)

_JOB_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None


def collect_status(settings: AppSettings | None = None) -> CollectProgress:
    """Current progress; if another process holds the lock, report external running."""
    progress = get_progress()
    if progress.status == "running":
        return progress
    if settings is not None and _lock_held(settings) and progress.status != "running":
        return CollectProgress(
            status="running",
            stage="feeds",
            message="Сбор уже идёт (лок: CLI или другой процесс)",
            external=True,
        )
    return progress


def start_collect_job(settings: AppSettings, *, since: str | None = None) -> CollectProgress:
    """Start collect in a daemon thread. If already running, return current status."""
    global _THREAD
    with _JOB_LOCK:
        current = collect_status(settings)
        if current.status == "running":
            return current
        if _lock_held(settings):
            begin_progress(external=True, message="Сбор уже идёт (лок: CLI или другой процесс)")
            return get_progress()

        begin_progress(message="Запуск сбора…")

        def worker() -> None:
            try:
                from fast_parser.collect_run import collect

                report = collect(
                    settings,
                    since=since,
                    interactive=False,
                    use_lock=True,
                    track_progress=True,
                )
                stats = report.stats
                update_progress(
                    items_new=stats.items_new,
                    items_errors=stats.feeds_error,
                    items_duplicate=stats.items_duplicate,
                    sources_total=stats.feeds_total,
                    sources_done=stats.feeds_total,
                )
                finish_progress(
                    ok=True,
                    message=(
                        f"Готово: новых {stats.items_new}, ошибок лент {stats.feeds_error}"
                        + (f", fulltext ок {stats.fulltext_ok}" if stats.fulltext_ran else "")
                    ),
                )
            except RuntimeError as exc:
                # Lock race with CLI/scheduler.
                finish_progress(ok=False, error=str(exc), message=str(exc))
            except Exception as exc:
                log.exception("фоновый сбор упал")
                finish_progress(ok=False, error=str(exc), message="Ошибка сбора")

        _THREAD = threading.Thread(target=worker, name="collect-job", daemon=True)
        _THREAD.start()
        return get_progress()


def _lock_held(settings: AppSettings) -> bool:
    path = Path(lock_path(settings))
    if not path.exists():
        return False
    # Try a non-destructive check: acquire would steal stale locks; peek via CollectLock logic.
    probe = CollectLock(path)
    if probe.acquire(stale_seconds=6 * 60 * 60):
        probe.release()
        return False
    return True
