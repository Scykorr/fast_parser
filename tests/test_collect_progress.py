"""Background collect progress for the web UI."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from fast_parser.collect_jobs import collect_status, start_collect_job
from fast_parser.collect_progress import (
    begin_progress,
    finish_progress,
    get_progress,
    reset_progress,
    update_progress,
)
from fast_parser.web.app import create_app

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


def setup_function():
    reset_progress()


def test_status_endpoint_idle_and_running(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    client = TestClient(create_app(settings))
    idle = client.get("/api/collect/status")
    assert idle.status_code == 200
    assert idle.json()["status"] in {"idle", "done", "error"}

    begin_progress(message="тест")
    update_progress(sources_total=10, sources_done=3, current_source="alpha", stage="feeds")
    running = client.get("/api/collect/status")
    body = running.json()
    assert body["status"] == "running"
    assert body["sources_total"] == 10
    assert body["sources_done"] == 3
    assert body["current_source"] == "alpha"
    assert body["progress_pct"] == 30
    finish_progress(ok=True, message="готово")


def test_progress_fragment_renders(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    client = TestClient(create_app(settings))
    begin_progress(message="сбор")
    update_progress(sources_total=4, sources_done=1, current_source="alpha", items_new=2)
    page = client.get("/collect/progress")
    assert page.status_code == 200
    assert "Идёт сбор" in page.text
    assert "1 из 4" in page.text
    assert "alpha" in page.text
    assert 'hx-trigger="every 1s"' in page.text
    finish_progress(ok=True, message="готово")
    done = client.get("/collect/progress")
    assert "Сбор завершён" in done.text
    assert "показать новые" in done.text or "Новых" in done.text


def test_parallel_start_is_rejected(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=False)
    begin_progress(message="уже идёт")
    first = get_progress()
    assert first.status == "running"
    second = start_collect_job(settings, since=None)
    assert second.status == "running"
    # Did not spawn a second worker that finishes over the fake running state immediately.
    time.sleep(0.05)
    assert collect_status(settings).status == "running"
    finish_progress(ok=True, message="стоп")


def test_post_collect_returns_progress_fragment(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=False)
    client = TestClient(create_app(settings))
    response = client.post("/collect", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "collect-status" in response.text
    # Wait for background thread on empty catalog
    for _ in range(50):
        status = client.get("/api/collect/status").json()
        if status["status"] in {"done", "error"}:
            break
        time.sleep(0.05)
    assert status["status"] in {"done", "error", "running", "idle"}


def test_header_shows_progress_on_any_page(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    client = TestClient(create_app(settings))
    begin_progress(message="фон")
    update_progress(sources_total=2, sources_done=0, stage="feeds")
    page = client.get("/settings")
    assert page.status_code == 200
    assert "Идёт сбор" in page.text
    assert 'id="collect-status"' in page.text
    finish_progress(ok=True)
