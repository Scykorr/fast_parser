"""In-process collect progress for the web UI (and optional CLI hooks)."""

from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone


@dataclass
class CollectProgress:
    status: str = "idle"  # idle | running | done | error
    stage: str = ""  # feeds | telegram | vk | fulltext | process | cluster | export | done
    started_at: str | None = None
    finished_at: str | None = None
    sources_total: int = 0
    sources_done: int = 0
    current_source: str = ""
    items_new: int = 0
    items_errors: int = 0
    items_duplicate: int = 0
    message: str | None = None
    error: str | None = None
    external: bool = False  # lock held by another process
    elapsed_seconds: float = 0.0

    def to_public(self) -> dict:
        payload = asdict(self)
        if self.status == "running" and self.sources_total > 0:
            payload["progress_pct"] = min(99, int(100 * self.sources_done / self.sources_total))
        elif self.status in {"done", "error"}:
            payload["progress_pct"] = 100
        else:
            payload["progress_pct"] = 0
        return payload


_LOCK = threading.Lock()
_STATE = CollectProgress()
_STARTED_MONO: float | None = None


def get_progress() -> CollectProgress:
    with _LOCK:
        snap = CollectProgress(**asdict(_STATE))
        if _STARTED_MONO is not None and snap.status == "running":
            snap.elapsed_seconds = max(0.0, time.monotonic() - _STARTED_MONO)
        return snap


def reset_progress() -> None:
    global _STARTED_MONO
    with _LOCK:
        for key, value in asdict(CollectProgress()).items():
            setattr(_STATE, key, value)
        _STARTED_MONO = None


def begin_progress(*, external: bool = False, message: str | None = None) -> CollectProgress:
    global _STARTED_MONO
    with _LOCK:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _STATE.status = "running"
        _STATE.stage = "feeds"
        _STATE.started_at = now
        _STATE.finished_at = None
        _STATE.sources_total = 0
        _STATE.sources_done = 0
        _STATE.current_source = ""
        _STATE.items_new = 0
        _STATE.items_errors = 0
        _STATE.items_duplicate = 0
        _STATE.message = message
        _STATE.error = None
        _STATE.external = external
        _STATE.elapsed_seconds = 0.0
        _STARTED_MONO = time.monotonic()
        return CollectProgress(**asdict(_STATE))


def update_progress(**fields) -> CollectProgress:
    with _LOCK:
        for key, value in fields.items():
            if hasattr(_STATE, key):
                setattr(_STATE, key, value)
        return CollectProgress(**asdict(_STATE))


def bump_source_done(*, current: str = "", new: int = 0, errors: int = 0, duplicate: int = 0) -> None:
    with _LOCK:
        _STATE.sources_done += 1
        if _STATE.sources_total:
            _STATE.sources_done = min(_STATE.sources_done, _STATE.sources_total)
        if current:
            _STATE.current_source = current
        _STATE.items_new += int(new)
        _STATE.items_errors += int(errors)
        _STATE.items_duplicate += int(duplicate)


def finish_progress(*, ok: bool, error: str | None = None, message: str | None = None) -> CollectProgress:
    global _STARTED_MONO
    with _LOCK:
        _STATE.status = "done" if ok else "error"
        _STATE.stage = "done"
        _STATE.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _STATE.current_source = ""
        _STATE.error = error
        if message is not None:
            _STATE.message = message
        if _STARTED_MONO is not None:
            _STATE.elapsed_seconds = max(0.0, time.monotonic() - _STARTED_MONO)
        _STARTED_MONO = None
        return CollectProgress(**asdict(_STATE))


def is_running() -> bool:
    with _LOCK:
        return _STATE.status == "running"
