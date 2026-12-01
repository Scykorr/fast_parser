"""Open the web UI in a browser exactly once, only after HTTP is ready.

Windows/Chrome often shows ERR_CONNECTION_REFUSED if the tab is opened on a
TCP connect that succeeds before uvicorn's ASGI stack answers. We wait for
GET /api/health → 200, then open a single tab and refuse any further opens
in this process (and in children via an environment flag).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ENV_OPENED = "FAST_PARSER_WEB_BROWSER_OPENED"
ENV_DISABLE = "FAST_PARSER_NO_BROWSER"

_LOCK = threading.Lock()
_OPENED = False
_LISTEN_MONO: float | None = None


def mark_listen() -> None:
    """Call once the TCP port accepts connections (for ms-since-listen logs)."""
    global _LISTEN_MONO
    with _LOCK:
        if _LISTEN_MONO is None:
            _LISTEN_MONO = time.monotonic()


def reset_browser_open_state() -> None:
    """Test helper: clear once-guard (does not clear the env flag)."""
    global _OPENED, _LISTEN_MONO
    with _LOCK:
        _OPENED = False
        _LISTEN_MONO = None


def already_opened() -> bool:
    with _LOCK:
        return _OPENED or os.environ.get(ENV_OPENED) == "1"


def _logs_dir(settings_config: Path | None = None) -> Path:
    if settings_config is not None:
        cfg = settings_config.resolve()
        # Usual layout: <root>/config/settings.yaml; tests may use <root>/settings.yaml.
        root = cfg.parent.parent if cfg.parent.name == "config" else cfg.parent
        return root / "logs"
    return Path.cwd() / "logs"


def _safe_console(line: str, *, file=None) -> None:
    stream = file or sys.stdout
    try:
        print(line, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        raw = (line + "\n").encode(encoding, errors="replace")
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            buf.write(raw)
            buf.flush()
        else:
            stream.write(raw.decode(encoding, errors="replace"))


def _write_log(line: str, *, config_path: Path | None = None) -> None:
    _safe_console(line)
    try:
        directory = _logs_dir(config_path)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "browser_open.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        _safe_console(f"Не удалось писать logs/browser_open.log: {exc}", file=sys.stderr)


def wait_http_ready(host: str, port: int, *, timeout: float = 45.0) -> bool:
    """Poll until GET /api/health returns HTTP 200 with a JSON body."""
    target = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    url = f"http://{target}:{port}/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            req = Request(url, headers={"Accept": "application/json", "Connection": "close"})
            with urlopen(req, timeout=1.5) as response:
                if response.status == 200:
                    raw = response.read().decode("utf-8", errors="replace")
                    body = json.loads(raw) if raw else {}
                    if body.get("version") is not None and body.get("status") in {"ok", "starting"}:
                        return True
        except (URLError, HTTPError, TimeoutError, OSError, ValueError):
            pass
        time.sleep(0.1)
    return False


def health_status(host: str, port: int) -> str | None:
    target = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    url = f"http://{target}:{port}/api/health"
    try:
        req = Request(url, headers={"Accept": "application/json", "Connection": "close"})
        with urlopen(req, timeout=1.5) as response:
            if response.status != 200:
                return None
            body = json.loads(response.read().decode("utf-8", errors="replace"))
            status = body.get("status")
            return str(status) if status else None
    except (URLError, HTTPError, TimeoutError, OSError, ValueError):
        return None


def default_webbrowser_open(url: str) -> bool:
    """Open URL in the existing browser window when possible (new=0)."""
    import webbrowser

    # new=0: same window if the browser supports it (Chrome on Windows via
    # os.startfile still usually adds one tab — we must not call this twice).
    return bool(webbrowser.open(url, new=0, autoraise=True))


def open_browser_once(
    url: str,
    *,
    opener: Callable[[str], bool] | None = None,
    config_path: Path | None = None,
    reason: str = "web",
) -> bool:
    """Open the browser at most once per process tree. Returns True if this call opened it."""
    global _OPENED

    if os.environ.get(ENV_DISABLE) in {"1", "true", "yes"}:
        _write_log(
            f"[browser] skip: {ENV_DISABLE} set (pid={os.getpid()})",
            config_path=config_path,
        )
        return False

    with _LOCK:
        if _OPENED or os.environ.get(ENV_OPENED) == "1":
            _write_log(
                f"[browser] skip: already opened (pid={os.getpid()} reason={reason} url={url})",
                config_path=config_path,
            )
            return False
        _OPENED = True
        os.environ[ENV_OPENED] = "1"

    ms_after = None
    with _LOCK:
        if _LISTEN_MONO is not None:
            ms_after = int((time.monotonic() - _LISTEN_MONO) * 1000)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ms_part = f", {ms_after} ms after listen" if ms_after is not None else ""
    _write_log(
        f"Открываю браузер: {url} (1 раз) pid={os.getpid()} at={stamp}{ms_part} reason={reason}",
        config_path=config_path,
    )

    open_fn = opener or default_webbrowser_open
    try:
        ok = bool(open_fn(url))
    except Exception as exc:
        _write_log(f"[browser] error: {exc!r} (pid={os.getpid()})", config_path=config_path)
        return False
    _write_log(
        f"[browser] done ok={ok} pid={os.getpid()} url={url}",
        config_path=config_path,
    )
    return ok
