"""Startup splash /api/startup stages and deferred bootstrap."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from fast_parser.web.app import create_app
from fast_parser.web_startup import (
    STAGES,
    get_startup,
    reset_startup,
    set_stage,
    write_splash_file,
)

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


def test_stage_sequence_marks_current_and_done():
    reset_startup()
    expected = [key for key, _, _ in STAGES]
    for i, (key, label, pct) in enumerate(STAGES[:-1]):
        set_stage(key, label)
        body = get_startup().to_public()
        assert body["ready"] is False
        assert body["stage"] == key
        assert body["progress_pct"] == pct
        assert [s["id"] for s in body["stages"]] == expected
        assert body["stages"][i]["current"] is True
        assert body["stages"][i]["done"] is False
        for earlier in body["stages"][:i]:
            assert earlier["done"] is True
            assert earlier["current"] is False
        for later in body["stages"][i + 1 :]:
            assert later["done"] is False
            assert later["current"] is False
    set_stage("ready", "Готово")
    done = get_startup().to_public()
    assert done["ready"] is True
    assert done["progress_pct"] == 100
    assert all(s["done"] for s in done["stages"])


def test_startup_endpoint_and_stage_order(tmp_path):
    reset_startup()
    set_stage("server", "Запуск сервера…")
    settings = settings_for(tmp_path, CATALOG)
    # Eager path used under pytest — ready immediately after create_app.
    client = TestClient(create_app(settings, eager=True))
    body = client.get("/api/startup").json()
    assert body["ready"] is True
    assert body["stage"] == "ready"
    assert body["progress_pct"] == 100
    assert [s["id"] for s in body["stages"]] == [key for key, _, _ in STAGES]
    health = client.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["ready"] is True


def test_loading_page_redirects_when_ready(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    client = TestClient(create_app(settings, eager=True))
    page = client.get("/loading", follow_redirects=False)
    assert page.status_code in {303, 307, 200}


def test_splash_file_contains_poll_and_target(tmp_path):
    path = write_splash_file("127.0.0.1", 8765, directory=tmp_path)
    text = path.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8765" in text
    assert "/api/startup" in text
    assert "progress_pct" in text
    assert "cdn" not in text.lower()


def test_deferred_bootstrap_sets_timings(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    reset_startup()
    set_stage("server")
    # Lifespan yields before bootstrap so the port can serve /loading first.
    with TestClient(create_app(settings, eager=False)) as client:
        deadline = time.monotonic() + 10
        body = client.get("/api/startup").json()
        while not body.get("ready") and time.monotonic() < deadline:
            time.sleep(0.05)
            body = client.get("/api/startup").json()
        assert body["ready"] is True
        assert "catalog" in body["timings_ms"] or "database" in body["timings_ms"]
        assert client.get("/").status_code == 200


def test_loading_available_before_bootstrap_finishes(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, CATALOG)
    reset_startup()
    gate = threading.Event()

    import fast_parser.web.app as web_app

    real = web_app._bootstrap_sync

    def blocked(app, settings):  # type: ignore[no-untyped-def]
        gate.wait(timeout=5)
        return real(app, settings)

    monkeypatch.setattr(web_app, "_bootstrap_sync", blocked)
    with TestClient(create_app(settings, eager=False)) as client:
        page = client.get("/loading")
        assert page.status_code == 200
        assert "Загрузка" in page.text or "fast_parser" in page.text
        boot = client.get("/api/startup").json()
        assert boot["ready"] is False
        gate.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if client.get("/api/startup").json().get("ready"):
                break
            time.sleep(0.05)
        assert client.get("/api/startup").json()["ready"] is True
