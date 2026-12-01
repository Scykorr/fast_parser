"""Browser must open exactly once for `web`; never for `run`."""

from __future__ import annotations

import socket
import threading
import time
from unittest.mock import patch

from fast_parser.cli import main, open_browser, run_web
from fast_parser.web_startup import get_startup

from conftest import settings_for

CATALOG = """
sources:
  - id: alpha
    name: Альфа
    type: test
    site: https://alpha.example
    status: ok
    rss: []
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_open_browser_helper_uses_webbrowser():
    with patch("webbrowser.open", return_value=True) as mocked:
        assert open_browser("http://127.0.0.1:9/loading") is True
        mocked.assert_called_once_with("http://127.0.0.1:9/loading")


def test_run_web_opens_browser_exactly_once(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    port = _free_port()
    opens: list[str] = []

    def opener(url: str) -> bool:
        opens.append(url)
        return True

    def target() -> None:
        import uvicorn

        orig_run = uvicorn.Server.run

        def run_and_exit(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            def _watch() -> None:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if get_startup().ready and opens:
                        self.should_exit = True
                        return
                    time.sleep(0.05)
                self.should_exit = True

            threading.Thread(target=_watch, daemon=True).start()
            return orig_run(self, *args, **kwargs)

        with patch.object(uvicorn.Server, "run", run_and_exit):
            run_web(
                settings,
                host="127.0.0.1",
                port=port,
                open_browser=True,
                browser_opener=opener,
            )

    thread = threading.Thread(target=target)
    thread.start()
    thread.join(timeout=40)
    assert thread.is_alive() is False
    assert len(opens) == 1
    assert opens[0].endswith("/loading")
    assert "file://" not in opens[0]


def test_run_web_no_browser_flag(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    port = _free_port()
    opens: list[str] = []

    import uvicorn

    orig_run = uvicorn.Server.run

    def run_and_exit(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        def _watch() -> None:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if get_startup().ready:
                    time.sleep(0.3)
                    self.should_exit = True
                    return
                time.sleep(0.05)
            self.should_exit = True

        threading.Thread(target=_watch, daemon=True).start()
        return orig_run(self, *args, **kwargs)

    with patch.object(uvicorn.Server, "run", run_and_exit):
        run_web(
            settings,
            host="127.0.0.1",
            port=port,
            open_browser=False,
            browser_opener=lambda url: opens.append(url) or True,
        )
    assert opens == []


def test_run_command_never_opens_browser(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, CATALOG)
    opens: list[str] = []

    monkeypatch.setattr("fast_parser.cli.open_browser", lambda url: opens.append(url) or True)
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: opens.append(str(url)) or True)

    class FakeStats:
        items_skipped_before_since = 0

    class FakeReport:
        stats = FakeStats()
        since = None
        export_chunks = 0

    monkeypatch.setattr("fast_parser.collect_run.collect", lambda *a, **k: FakeReport())
    monkeypatch.setattr("fast_parser.cli.format_run", lambda stats: "ok")
    monkeypatch.setattr("fast_parser.cli.load_settings", lambda *a, **k: settings)

    code = main(["--config", str(settings.config_path), "run", "--since", "2020-01-01", "--no-browser"])
    assert code == 0
    assert opens == []


def test_reuse_instance_opens_once(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    opens: list[str] = []
    with patch("fast_parser.cli._probe_our_web", return_value=True):
        code = run_web(
            settings,
            host="127.0.0.1",
            port=9999,
            open_browser=True,
            browser_opener=lambda url: opens.append(url) or True,
        )
    assert code == 0
    assert len(opens) == 1
    assert opens[0].endswith("/")
    assert "/loading" not in opens[0]
