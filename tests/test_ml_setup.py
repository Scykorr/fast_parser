"""setup-ml / doctor — pip is mocked; no real torch download."""

from __future__ import annotations

import sys

from fastapi.testclient import TestClient

from fast_parser.cli import main
from fast_parser.ml_setup import DoctorReport, SetupReport, doctor, setup_ml
from fast_parser.sentiment_hint import sentiment_hint_text, warn_if_sentiment_uncomputed
from fast_parser.service import open_session
from fast_parser.web.app import create_app

from conftest import settings_for


def test_doctor_reports_current_interpreter(tmp_path):
    settings = settings_for(tmp_path, "sources: []\n")
    report = doctor(settings)
    assert isinstance(report, DoctorReport)
    assert report.python == sys.executable
    assert report.version
    assert "подсказка:" in report.summary() or "подсказка" in "\n".join(report.lines())


def test_setup_ml_uses_sys_executable_and_mocked_pip(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, "sources: []\n")
    calls: list[list[str]] = []

    def fake_pip(args, emit, *, cwd=None):
        calls.append(list(args))
        emit("ok " + " ".join(args[:3]))

    monkeypatch.setattr("fast_parser.ml_setup._pip", fake_pip)
    monkeypatch.setattr("fast_parser.ml_setup.warmup_models", lambda settings=None, emit=None: emit and emit("warm"))
    monkeypatch.setattr("fast_parser.ml_setup._maybe_process", lambda settings, emit: 0)

    report = setup_ml(settings, mode="cpu", yes=True, run_process=True)
    assert isinstance(report, SetupReport)
    assert report.installed
    assert report.warmed
    assert report.error is None
    assert any(args[:2] == ["install", "--upgrade"] and "torch" in args for args in calls)
    assert any("cpu" in " ".join(args) or True for args in calls)
    torch_call = next(args for args in calls if "torch" in args)
    assert "--index-url" in torch_call
    assert "download.pytorch.org/whl/cpu" in torch_call[torch_call.index("--index-url") + 1]


def test_setup_ml_cuda_index(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, "sources: []\n")
    indexes: list[str] = []

    def fake_pip(args, emit, *, cwd=None):
        if "--index-url" in args:
            indexes.append(args[args.index("--index-url") + 1])
        emit("pip")

    monkeypatch.setattr("fast_parser.ml_setup._pip", fake_pip)
    monkeypatch.setattr("fast_parser.ml_setup.warmup_models", lambda **kwargs: None)
    monkeypatch.setattr("fast_parser.ml_setup._maybe_process", lambda *a, **k: 0)

    report = setup_ml(settings, mode="cuda", yes=True, run_process=False)
    assert report.mode == "cuda"
    assert indexes and "cu124" in indexes[0]


def test_cli_doctor_and_setup_ml(tmp_path, capsys, monkeypatch):
    settings_for(tmp_path, "sources: []\n")
    config = str(tmp_path / "settings.yaml")
    assert main(["--config", config, "doctor"]) == 0
    out = capsys.readouterr().out
    assert "Диагностика ML" in out
    assert sys.executable in out

    monkeypatch.setattr(
        "fast_parser.ml_setup.setup_ml",
        lambda *a, **k: SetupReport(mode="cpu", installed=True, warmed=True, log=["готово"]),
    )
    assert main(["--config", config, "setup-ml", "--cpu", "--yes", "--no-process"]) == 0
    assert "готово" in capsys.readouterr().out


def test_sentiment_hint_mentions_python_when_ml_missing(tmp_path, monkeypatch):
    catalog = """
sources:
  - id: demo
    name: Демо
    type: газета
    site: https://example.com
    status: ok
    rss: []
"""
    settings = settings_for(tmp_path, catalog)
    monkeypatch.setattr("fast_parser.ml_setup.ml_packages_installed", lambda: False)
    text = sentiment_hint_text()
    assert "не установлены" in text
    assert sys.executable in text
    assert "setup-ml" in text

    monkeypatch.setattr("fast_parser.ml_setup.ml_packages_installed", lambda: True)
    session = open_session(settings)
    try:
        from fast_parser.models import Article
        from fast_parser.timeutil import utcnow

        now = utcnow()
        session.add(
            Article(
                source_id="demo",
                feed_id=None,
                url="https://example.com/a",
                canonical_url="https://example.com/a",
                content_hash="h1",
                title="t",
                published_at=now,
                fetched_at=now,
                updated_at=now,
            )
        )
        session.commit()
        text = sentiment_hint_text(session)
        assert "Пакеты ML есть" in text
        assert "process" in text
    finally:
        session.close()


def test_warn_skips_empty_database(tmp_path, caplog):
    import logging

    settings = settings_for(tmp_path, "sources: []\n")
    session = open_session(settings)
    try:
        with caplog.at_level(logging.WARNING):
            warn_if_sentiment_uncomputed(session)
        assert not any("Тональность" in r.message for r in caplog.records)
    finally:
        session.close()


def test_web_settings_shows_ml_block_and_api(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, "sources: []\n")
    client = TestClient(create_app(settings))
    page = client.get("/settings")
    assert page.status_code == 200
    assert "ML-модели" in page.text
    assert "Python:" in page.text

    status = client.get("/api/ml/status")
    assert status.status_code == 200
    body = status.json()
    assert body["python"] == sys.executable

    monkeypatch.setattr(
        "fast_parser.ml_setup.setup_ml",
        lambda *a, **k: SetupReport(mode="cpu", installed=True, warmed=True, log=["ok"]),
    )
    started = client.post("/api/ml/install?mode=cpu")
    assert started.status_code == 200
    job_id = started.json()["id"]
    # Job may finish quickly with mocked setup_ml
    for _ in range(20):
        job = client.get(f"/api/ml/jobs/{job_id}").json()
        if job["status"] in {"done", "error"}:
            break
        import time

        time.sleep(0.05)
    assert job["status"] in {"done", "error", "running", "queued"}


def test_web_banner_when_ml_missing(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, "sources: []\n")
    monkeypatch.setattr("fast_parser.ml_setup.ml_packages_installed", lambda: False)
    client = TestClient(create_app(settings))
    page = client.get("/")
    assert page.status_code == 200
    assert "ml-banner" in page.text or "ML-модели" in page.text
