"""Simple cross-platform collect lock. No extra packages."""

from __future__ import annotations

import os
import time
from pathlib import Path


class CollectLock:
    """Exclusive lock file with stale-PID recovery."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._held = False

    def acquire(self, *, stale_seconds: float = 6 * 60 * 60) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            if not _stale(self.path, stale_seconds=stale_seconds):
                return False
            try:
                self.path.unlink()
            except OSError:
                return False
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()} {time.time():.0f}\n")
        self._held = True
        return True

    def release(self) -> None:
        if not self._held:
            return
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass
        self._held = False

    def __enter__(self) -> "CollectLock":
        if not self.acquire():
            raise RuntimeError(f"Сбор уже идёт (лок {self.path})")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _stale(path: Path, *, stale_seconds: float) -> bool:
    try:
        raw = path.read_text(encoding="utf-8").strip().split()
        pid = int(raw[0])
        started = float(raw[1]) if len(raw) > 1 else 0.0
    except (OSError, ValueError, IndexError):
        return True
    if started and (time.time() - started) > stale_seconds:
        return True
    return not _pid_alive(pid)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
