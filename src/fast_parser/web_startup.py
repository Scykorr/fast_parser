"""Startup progress for `fast-parser web` (splash screen + /api/startup)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

STAGES: list[tuple[str, str, int]] = [
    ("server", "Запуск сервера", 8),
    ("database", "БД и миграции", 28),
    ("catalog", "Каталог источников", 58),
    ("ml", "ML-модели", 78),
    ("scheduler", "Планировщик", 92),
    ("ready", "Готово", 100),
]

_LOCK = threading.Lock()
_STATE: "StartupState | None" = None


@dataclass
class StartupState:
    stage: str = "server"
    message: str = "Запуск сервера…"
    ready: bool = False
    error: str | None = None
    hint: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    ml_loading: bool = False
    ml_ready: bool = False
    timings_ms: dict[str, float] = field(default_factory=dict)

    def progress_pct(self) -> int:
        for key, _label, pct in STAGES:
            if key == self.stage:
                return pct
        return 0

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def to_public(self) -> dict:
        current_pct = self.progress_pct()
        stages = [
            {
                "id": key,
                "label": label,
                "done": self.ready or pct < current_pct,
                "current": key == self.stage and not self.ready,
            }
            for key, label, pct in STAGES
        ]
        return {
            "ready": self.ready,
            "stage": self.stage,
            "message": self.message,
            "progress_pct": 100 if self.ready else self.progress_pct(),
            "elapsed_seconds": round(self.elapsed_seconds(), 2),
            "error": self.error,
            "hint": self.hint,
            "ml_loading": self.ml_loading,
            "ml_ready": self.ml_ready,
            "stages": stages,
            "timings_ms": dict(self.timings_ms),
        }


def reset_startup() -> StartupState:
    global _STATE
    with _LOCK:
        _STATE = StartupState()
        return _STATE


def get_startup() -> StartupState:
    global _STATE
    with _LOCK:
        if _STATE is None:
            _STATE = StartupState(ready=True, stage="ready", message="Готово")
        return _STATE


def set_stage(stage: str, message: str | None = None) -> None:
    state = get_startup()
    label = next((lab for key, lab, _ in STAGES if key == stage), stage)
    with _LOCK:
        state.stage = stage
        state.message = message or label
        if stage == "ready":
            state.ready = True
            state.error = None


def mark_timing(stage: str, ms: float) -> None:
    state = get_startup()
    with _LOCK:
        state.timings_ms[stage] = round(ms, 1)


def fail_startup(error: str, hint: str | None = None) -> None:
    state = get_startup()
    with _LOCK:
        state.error = error
        state.hint = hint
        state.ready = False


def set_ml_loading(loading: bool, *, ready: bool = False) -> None:
    state = get_startup()
    with _LOCK:
        state.ml_loading = loading
        if ready:
            state.ml_ready = True
            state.ml_loading = False


def write_splash_file(host: str, port: int, *, directory: Path | None = None) -> Path:
    """Offline splash HTML (file://) that polls /api/startup and redirects."""
    target = f"http://{host}:{port}"
    directory = directory or Path.cwd() / "data"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "web_splash.html"
    html = (
        _SPLASH_HTML.replace("__TARGET__", target)
        .replace("__HOST__", host)
        .replace("__PORT__", str(port))
    )
    path.write_text(html, encoding="utf-8")
    return path


_SPLASH_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>fast_parser — загрузка</title>
  <style>
    :root {
      --bg: #1a1814;
      --fg: #f2ebe0;
      --muted: #a89f90;
      --accent: #c4a35a;
      --err: #e07070;
      --bar: #3a3530;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: grid; place-items: center;
      font-family: "Segoe UI", "PT Sans", sans-serif;
      background: radial-gradient(ellipse at 30% 20%, #2a241c, var(--bg));
      color: var(--fg);
    }
    .card {
      width: min(28rem, 92vw); padding: 1.75rem 1.5rem 1.4rem;
      border: 1px solid #3d3830; border-radius: 12px;
      background: rgba(26,24,20,0.92);
    }
    h1 { margin: 0 0 0.35rem; font-size: 1.35rem; font-weight: 650; letter-spacing: 0.02em; }
    .sub { color: var(--muted); margin: 0 0 1.1rem; font-size: 0.95rem; }
    .bar {
      height: 0.55rem; background: var(--bar); border-radius: 999px; overflow: hidden;
      margin: 0.75rem 0 0.5rem;
    }
    .fill {
      height: 100%; width: 0%; background: linear-gradient(90deg, #8a7040, var(--accent));
      transition: width 0.35s ease;
    }
    .meta { display: flex; justify-content: space-between; color: var(--muted); font-size: 0.85rem; }
    ol { margin: 1rem 0 0; padding-left: 1.2rem; color: var(--muted); font-size: 0.9rem; }
    ol li.current { color: var(--fg); font-weight: 600; }
    ol li.done { color: #8fbf8a; }
    .error { margin-top: 1rem; color: var(--err); white-space: pre-wrap; }
    .hint { margin-top: 0.4rem; color: var(--muted); font-size: 0.9rem; }
    code { background: #2c2822; padding: 0.1rem 0.35rem; border-radius: 4px; }
  </style>
</head>
<body>
  <div class="card" id="card">
    <h1>fast_parser</h1>
    <p class="sub" id="message">Запуск сервера…</p>
    <div class="bar"><div class="fill" id="fill"></div></div>
    <div class="meta"><span id="pct">0%</span><span id="elapsed">0 с</span></div>
    <ol id="stages"></ol>
    <div class="error" id="error" hidden></div>
    <div class="hint" id="hint" hidden></div>
  </div>
  <script>
    const TARGET = "__TARGET__";
    const HEALTH = TARGET + "/api/startup";
    const started = Date.now();
    const stagesEl = document.getElementById("stages");
    const fill = document.getElementById("fill");
    const pct = document.getElementById("pct");
    const message = document.getElementById("message");
    const elapsed = document.getElementById("elapsed");
    const errorEl = document.getElementById("error");
    const hintEl = document.getElementById("hint");
    let redirected = false;

    function tickClock() {
      const sec = Math.floor((Date.now() - started) / 1000);
      elapsed.textContent = sec + " с";
    }
    setInterval(tickClock, 250);

    function render(data) {
      message.textContent = data.message || "Загрузка…";
      const p = data.progress_pct || 0;
      fill.style.width = p + "%";
      pct.textContent = p + "%";
      if (Array.isArray(data.stages)) {
        stagesEl.innerHTML = data.stages.map(function (s) {
          var cls = s.done ? "done" : (s.current ? "current" : "");
          return "<li class=\\"" + cls + "\\">" + s.label + "</li>";
        }).join("");
      }
      if (data.error) {
        errorEl.hidden = false;
        errorEl.textContent = data.error;
        if (data.hint) {
          hintEl.hidden = false;
          hintEl.innerHTML = data.hint;
        }
        return;
      }
      if (data.ready && !redirected) {
        redirected = true;
        message.textContent = "Готово — открываем интерфейс…";
        fill.style.width = "100%";
        pct.textContent = "100%";
        location.replace(TARGET + "/");
      }
    }

    async function poll() {
      try {
        const res = await fetch(HEALTH, { cache: "no-store" });
        if (res.ok) {
          render(await res.json());
        }
      } catch (e) {
        message.textContent = "Ожидание сервера на __HOST__:__PORT__…";
      }
      if (!redirected) setTimeout(poll, 400);
    }
    poll();
  </script>
</body>
</html>
"""
