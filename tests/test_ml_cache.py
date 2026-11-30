"""HF/torch cache path checks — isolated from the host HF_HOME."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from fast_parser.cli import main
from fast_parser.ml_cache import (
    ensure_ml_cache,
    fix_project_cache,
    inspect_caches,
    probe_path,
)
from fast_parser.web.app import create_app

from conftest import settings_for


def _clear_cache_env(monkeypatch):
    for key in (
        "HF_HOME",
        "HF_HUB_CACHE",
        "TRANSFORMERS_CACHE",
        "SENTENCE_TRANSFORMERS_HOME",
        "TORCH_HOME",
    ):
        monkeypatch.delenv(key, raising=False)


def test_probe_missing_path(tmp_path):
    missing = tmp_path / "no_such" / "deep" / "cache"
    # parent tmp_path exists → mkdir should succeed
    ok = probe_path(missing, name="test", set_in_env=False)
    assert ok.ok
    assert missing.exists()


def test_probe_nonexistent_drive_like_path(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    # Simulate a path whose root cannot exist: use a file as "parent" blocker
    blocker = tmp_path / "file_not_dir"
    blocker.write_text("x", encoding="utf-8")
    bad = blocker / "cache"
    check = probe_path(bad, name="HF_HOME", set_in_env=True)
    assert not check.ok
    assert check.error
    assert "doctor --fix" in (check.hint or "") or "Remove-Item" in (check.hint or "") or "unset" in (
        check.hint or ""
    )


def test_probe_not_writable(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    root = tmp_path / "ro_cache"
    root.mkdir()

    original = Path.write_text

    def guarded(self, *args, **kwargs):
        if self.name == ".fast_parser_write_probe":
            raise OSError("read-only filesystem")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", guarded)
    check = probe_path(root, name="HF_HOME", set_in_env=True)
    assert not check.ok
    assert "запись" in (check.error or "").casefold() or "read-only" in (check.error or "")


def test_inspect_reports_broken_hf_home(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    settings = settings_for(tmp_path, "sources: []\n")
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HF_HOME", str(blocker / "hf"))
    report = inspect_caches(settings)
    broken = [c for c in report.checks if c.name == "HF_HOME"]
    assert broken and not broken[0].ok
    assert "HF_HOME" in (report.hint or "")


def test_ensure_falls_back_to_project_cache(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    settings = settings_for(tmp_path, "sources: []\n")
    blocker = tmp_path / "broken"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HF_HOME", str(blocker / "hf"))
    monkeypatch.setenv("TRANSFORMERS_CACHE", str(blocker / "tf"))
    # Reset module flag so ensure runs
    import fast_parser.ml_cache as mc

    monkeypatch.setattr(mc, "_APPLIED", False)
    report = ensure_ml_cache(settings)
    assert report.applied_fallback
    assert Path(os.environ["HF_HOME"]).exists()
    assert str(tmp_path) in os.environ["HF_HOME"] or "hf_cache" in os.environ["HF_HOME"]
    # Bad transformers override should be cleared or replaced
    tf = os.environ.get("TRANSFORMERS_CACHE")
    if tf:
        assert Path(tf).exists() or "hf_cache" in tf


def test_doctor_fix_writes_config(tmp_path, monkeypatch, capsys):
    _clear_cache_env(monkeypatch)
    settings = settings_for(tmp_path, "sources: []\n")
    config = str(tmp_path / "settings.yaml")
    blocker = tmp_path / "nope"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HF_HOME", str(blocker / "hf"))
    import fast_parser.ml_cache as mc

    monkeypatch.setattr(mc, "_APPLIED", False)
    assert main(["--config", config, "doctor", "--fix"]) == 0
    out = capsys.readouterr().out
    assert "кэш" in out.casefold() or "ml_cache" in out or "data" in out
    raw = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    assert raw["pipeline"]["ml_cache"]
    assert Path(os.environ["HF_HOME"]).exists()


def test_doctor_lists_cache_section(tmp_path, monkeypatch, capsys):
    _clear_cache_env(monkeypatch)
    settings_for(tmp_path, "sources: []\n")
    assert main(["--config", str(tmp_path / "settings.yaml"), "doctor"]) in {0, 1}
    out = capsys.readouterr().out
    assert "HF_HOME" in out
    assert "Диагностика ML" in out


def test_fix_project_cache_api(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    settings = settings_for(tmp_path, "sources: []\n")
    import fast_parser.ml_cache as mc

    monkeypatch.setattr(mc, "_APPLIED", False)
    report = fix_project_cache(settings)
    assert report.fixed
    assert settings.pipeline.ml_cache
    raw = yaml.safe_load(Path(settings.config_path).read_text(encoding="utf-8"))
    assert raw["pipeline"]["ml_cache"]


def test_web_settings_shows_cache_and_fix(tmp_path, monkeypatch):
    _clear_cache_env(monkeypatch)
    settings = settings_for(tmp_path, "sources: []\n")
    blocker = tmp_path / "bad"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HF_HOME", str(blocker / "hf"))
    import fast_parser.ml_cache as mc

    monkeypatch.setattr(mc, "_APPLIED", False)
    client = TestClient(create_app(settings))
    page = client.get("/settings")
    assert page.status_code == 200
    assert "кэш моделей" in page.text.casefold() or "кэш" in page.text
    # Fix endpoint
    resp = client.post("/settings/ml-cache", follow_redirects=False)
    assert resp.status_code in {303, 302}
    raw = yaml.safe_load(Path(settings.config_path).read_text(encoding="utf-8"))
    assert raw.get("pipeline", {}).get("ml_cache")


def test_tests_do_not_require_host_hf_home(tmp_path, monkeypatch):
    """Regression: suite must work even if HF_HOME points nowhere."""
    _clear_cache_env(monkeypatch)
    monkeypatch.setenv("HF_HOME", str(Path("/nonexistent_drive_fast_parser_xyz/hf")))
    settings = settings_for(tmp_path, "sources: []\n")
    import fast_parser.ml_cache as mc

    monkeypatch.setattr(mc, "_APPLIED", False)
    report = ensure_ml_cache(settings)
    assert report.applied_fallback or Path(os.environ.get("HF_HOME", ".")).exists()
