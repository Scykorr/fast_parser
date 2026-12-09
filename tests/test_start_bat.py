"""Windows launchers must not open the browser; port read must not break cmd.exe."""

from __future__ import annotations

from pathlib import Path

import pytest

from fast_parser.print_web_port import main as print_web_port_main

ROOT = Path(__file__).resolve().parents[1]


def test_print_web_port_prints_int(capsys, monkeypatch, tmp_path):
    from conftest import settings_for

    catalog = """
sources:
  - id: a
    name: A
    type: test
    site: https://a.example
    status: ok
    rss: []
"""
    settings = settings_for(tmp_path, catalog)
    monkeypatch.setattr("fast_parser.config.load_settings", lambda *a, **k: settings)
    assert print_web_port_main() == 0
    out = capsys.readouterr().out.strip()
    assert out.isdigit()


@pytest.mark.parametrize("name", ["start.bat", "web.bat", "run.bat", "process.bat", "process_all.bat"])
def test_bat_files_do_not_open_browser(name: str):
    path = ROOT / name
    assert path.is_file(), f"missing {name}"
    # Strip rem/echo lines — only executable cmds can open a browser early.
    code_lines = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.lower().startswith("rem ") or stripped.lower().startswith("echo "):
            continue
        code_lines.append(stripped)
    code = "\n".join(code_lines).lower()
    # cmd `start "" http://...` or `start http://` open a tab before the server is up
    assert not any(line.lstrip().startswith("start ") for line in code.splitlines())
    assert "start http" not in code
    assert 'start ""' not in code
    # nested python -c "from ... breaks cmd quoting on Windows
    if name in {"start.bat", "web.bat"}:
        full = path.read_text(encoding="utf-8", errors="replace")
        assert '-c "from fast_parser' not in full
        assert "-m fast_parser.print_web_port" in full
        assert "-m fast_parser web" in full


def test_start_bat_does_not_invoke_start_builtin():
    text = (ROOT / "start.bat").read_text(encoding="utf-8", errors="replace")
    for raw in text.splitlines():
        s = raw.strip().lower()
        if s.startswith("rem ") or s.startswith("echo "):
            continue
        assert not s.startswith("start "), raw
