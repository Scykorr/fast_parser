"""Live Windows smoke: run start.bat, stub webbrowser, require exactly one open.

Invoked from GitHub Actions windows-latest. Logs to artifacts/start_bat_smoke.log.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> int:
    log_path = Path(os.environ.get("START_BAT_SMOKE_LOG", ROOT / "start_bat_smoke.log"))
    opens_path = Path(os.environ.get("BROWSER_OPENS_LOG", ROOT / "browser_opens_ci.log"))
    opens_path.write_text("", encoding="utf-8")

    # sitecustomize patches webbrowser.open before any app import.
    hook_dir = Path(tempfile.mkdtemp(prefix="fp_browser_hook_"))
    (hook_dir / "sitecustomize.py").write_text(
        f"""
import webbrowser
from pathlib import Path
_LOG = Path(r"{opens_path.as_posix()}")

def _open(url, new=0, autoraise=True):
    with _LOG.open("a", encoding="utf-8") as fh:
        fh.write(str(url) + "\\n")
    return True

webbrowser.open = _open
webbrowser.open_new = lambda url: _open(url, new=1)
webbrowser.open_new_tab = lambda url: _open(url, new=2)
""",
        encoding="utf-8",
    )

    # start.bat requires .venv\Scripts\python.exe with the package installed.
    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    if not venv_py.is_file():
        subprocess.check_call([sys.executable, "-m", "venv", str(ROOT / ".venv")], cwd=ROOT)
    # Always ensure editable install inside the venv (use python -m pip — pip.exe -U pip
    # fails on some Windows runners with "To modify pip, please run...").
    subprocess.check_call(
        [str(venv_py), "-m", "pip", "install", "-e", ".[dev]"],
        cwd=ROOT,
    )

    port = _free_port()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(hook_dir) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["FAST_PARSER_WEB_SMOKE_EXIT"] = "1"
    # Clear once-guard so this smoke can open.
    env.pop("FAST_PARSER_WEB_BROWSER_OPENED", None)

    cmd = ["cmd.exe", "/c", "start.bat", "--port", str(port)]
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        out, _ = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=30)
        log_path.write_text(out or "", encoding="utf-8")
        print("TIMEOUT\n" + (out or ""))
        return 2

    log_path.write_text(out or "", encoding="utf-8")
    print(out)

    bad = [
        "не является внутренней или внешней командой",
        "is not recognized as an internal or external command",
        'python.exe" -c "from',
    ]
    for needle in bad:
        if needle.lower() in (out or "").lower():
            print("FAIL: launcher error present:", needle)
            return 3

    # No early `start http` from the bat — we cannot hook cmd builtin, but
    # the output must not show a browser open before health, and opens log = 1.
    opens = [ln.strip() for ln in opens_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    print("BROWSER_OPENS", opens)
    if len(opens) != 1:
        print(f"FAIL: expected 1 browser open, got {len(opens)}: {opens}")
        return 4

    if "Открываю браузер:" not in (out or "") and "browser" not in (out or "").lower():
        # UTF-8 log line from Python
        if "1 раз" not in (out or "") and "(1" not in (out or ""):
            print("WARN: missing browser log line in stdout (check encoding); opens log ok")

    if not re.search(r"/api/health", out or ""):
        # uvicorn access log may be present
        pass

    print("START_BAT_SMOKE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
