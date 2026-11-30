"""Install and diagnose the optional ML stack in the *current* interpreter."""

from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

TORCH_CPU_INDEX = "https://download.pytorch.org/whl/cpu"
TORCH_CUDA_INDEX = "https://download.pytorch.org/whl/cu124"

DEFAULT_SENTIMENT_MODEL = "seara/rubert-tiny2-russian-sentiment"
DEFAULT_CATEGORY_MODEL = "cointegrated/rubert-tiny2"

LogFn = Callable[[str], None]


@dataclass
class DoctorReport:
    python: str
    version: str
    venv: str | None
    package_root: str | None
    torch: bool
    torch_version: str | None
    cuda: bool
    transformers: bool
    transformers_version: str | None
    numpy: bool
    sentence_transformers: bool  # optional; not required by [ml]
    sentiment_model: str
    category_model: str
    sentiment_cached: bool
    category_cached: bool
    articles_total: int
    without_sentiment: int
    without_event_id: int
    hint: str
    without_fulltext: int = 0
    fulltext_by_source: list[dict] = field(default_factory=list)
    cache_hint: str | None = None
    cache_effective: str | None = None
    cache_ok: bool = True
    cache_lines: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        rows = [
            f"Python: {self.python}",
            f"Пакет fast-parser: {self.version}",
            f"venv: {self.venv or 'нет (системный/глобальный интерпретатор)'}",
            f"корень пакета: {self.package_root or '—'}",
            f"torch: {'да ' + (self.torch_version or '') if self.torch else 'нет'}"
            + (f", CUDA={self.cuda}" if self.torch else ""),
            f"transformers: {'да ' + (self.transformers_version or '') if self.transformers else 'нет'}",
            f"numpy: {'да' if self.numpy else 'нет'}",
            f"sentence-transformers: {'да (не обязателен)' if self.sentence_transformers else 'нет (не нужен для тональности)'}",
            f"модель тональности: {self.sentiment_model} — {'в кэше' if self.sentiment_cached else 'ещё не скачана'}",
            f"модель рубрик: {self.category_model} — {'в кэше' if self.category_cached else 'ещё не скачана'}",
            f"статей: {self.articles_total}, без тональности: {self.without_sentiment}, без event_id: {self.without_event_id}",
            f"без полного текста: {self.without_fulltext}",
        ]
        for row in self.fulltext_by_source[:12]:
            rows.append(f"  {row.get('name') or row.get('source_id')}: {row.get('count')}")
        if self.cache_lines:
            rows.append("кэш моделей:")
            rows.extend(f"  {line}" for line in self.cache_lines)
        if self.cache_hint:
            rows.append(f"кэш: {self.cache_hint}")
        rows.append(f"подсказка: {self.hint}")
        return rows

    def summary(self) -> str:
        return "Диагностика ML\n" + "\n".join(f"  {line}" for line in self.lines())

    def to_public(self) -> dict:
        return asdict(self)


@dataclass
class SetupReport:
    mode: str  # cpu | cuda
    installed: bool
    warmed: bool
    processed: int = 0
    log: list[str] = field(default_factory=list)
    error: str | None = None

    def summary(self) -> str:
        status = "готово" if self.installed and not self.error else "ошибка"
        lines = [f"setup-ml ({self.mode}): {status}"]
        for item in self.log[-12:]:
            lines.append(f"  {item}")
        if self.error:
            lines.append(f"  ошибка: {self.error}")
        elif self.warmed:
            lines.append("  модели прогреты")
        if self.processed:
            lines.append(f"  process: размечено {self.processed}")
        return "\n".join(lines)


@dataclass
class MlJob:
    id: str
    status: str = "queued"  # queued | running | done | error
    mode: str = "cpu"
    progress: int = 0
    log: list[str] = field(default_factory=list)
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    finished_at: str | None = None

    def to_public(self) -> dict:
        return asdict(self)


_JOBS: dict[str, MlJob] = {}
_LOCK = threading.Lock()


def ml_packages_installed() -> bool:
    """True when both torch and transformers import in this interpreter."""
    return _has("torch") and _has("transformers")


def doctor(
    settings=None,
    *,
    sentiment_model: str | None = None,
    category_model: str | None = None,
    fix: bool = False,
) -> DoctorReport:
    from fast_parser import __version__
    from fast_parser.ml_cache import ensure_ml_cache, fix_project_cache, inspect_caches

    if fix and settings is not None:
        cache = fix_project_cache(settings)
    else:
        cache = inspect_caches(settings)

    sent = sentiment_model or _sentiment_name(settings)
    cat = category_model or _category_name(settings)
    torch_ok = _has("torch")
    torch_ver = None
    cuda = False
    if torch_ok:
        import torch

        torch_ver = getattr(torch, "__version__", "?")
        try:
            cuda = bool(torch.cuda.is_available())
        except Exception:
            cuda = False
    tr_ok = _has("transformers")
    tr_ver = None
    if tr_ok:
        import transformers

        tr_ver = getattr(transformers, "__version__", "?")

    articles_total = without_sentiment = without_event = without_fulltext = 0
    fulltext_by_source: list[dict] = []
    if settings is not None:
        articles_total, without_sentiment, without_event = _article_gaps(settings)
        from fast_parser.rss.fulltext import fulltext_gaps_by_source
        from fast_parser.service import open_session

        session = open_session(settings)
        try:
            fulltext_by_source = fulltext_gaps_by_source(
                session, min_chars=settings.collector.fulltext_min_chars
            )
            without_fulltext = sum(int(row["count"]) for row in fulltext_by_source)
        finally:
            session.close()

    cache_ok = not any(c.set_in_env and not c.ok for c in cache.checks)
    hint = _hint(
        packages=torch_ok and tr_ok,
        without_sentiment=without_sentiment,
        sentiment_cached=model_cached(sent),
        category_cached=model_cached(cat),
        cache_ok=cache_ok,
    )
    if without_fulltext and "полный текст" not in hint.casefold():
        hint = (
            f"{hint}; без полного текста: {without_fulltext} "
            "(fast-parser fulltext --retry-failed)"
        )
    return DoctorReport(
        python=sys.executable,
        version=__version__,
        venv=os.environ.get("VIRTUAL_ENV") or _detect_venv(),
        package_root=_package_root(),
        torch=torch_ok,
        torch_version=torch_ver,
        cuda=cuda,
        transformers=tr_ok,
        transformers_version=tr_ver,
        numpy=_has("numpy"),
        sentence_transformers=_has("sentence_transformers"),
        sentiment_model=sent,
        category_model=cat,
        sentiment_cached=model_cached(sent),
        category_cached=model_cached(cat),
        articles_total=articles_total,
        without_sentiment=without_sentiment,
        without_event_id=without_event,
        without_fulltext=without_fulltext,
        fulltext_by_source=fulltext_by_source,
        hint=hint,
        cache_hint=cache.hint,
        cache_effective=cache.effective,
        cache_ok=cache_ok,
        cache_lines=cache.lines(),
    )


def setup_ml(
    settings=None,
    *,
    mode: str | None = None,
    yes: bool = False,
    run_process: bool = True,
    log_fn: LogFn | None = None,
) -> SetupReport:
    """Install [ml] into the current interpreter, warm models, optionally process."""
    chosen = _resolve_mode(mode)
    report = SetupReport(mode=chosen, installed=False, warmed=False)
    sink = log_fn or (lambda line: report.log.append(line) or log.info("%s", line))

    def emit(line: str) -> None:
        report.log.append(line)
        sink(line)

    emit(f"интерпретатор: {sys.executable}")
    emit(f"режим torch: {chosen}")
    if not yes and sys.stdin.isatty():
        answer = input(f"Установить ML в {sys.executable}? [y/N] ").strip().casefold()
        if answer not in {"y", "yes", "д", "да"}:
            report.error = "отменено"
            emit("отменено пользователем")
            return report

    try:
        from fast_parser.ml_cache import ensure_ml_cache

        cache = ensure_ml_cache(settings)
        if cache.applied_fallback:
            emit(f"кэш моделей: {cache.effective}")
        _install_torch(chosen, emit)
        _install_ml_extras(emit)
        report.installed = True
        emit("пакеты установлены")
        warmup_models(settings, emit=emit)
        report.warmed = True
        emit("готово")
        if run_process and settings is not None:
            processed = _maybe_process(settings, emit)
            report.processed = processed
    except Exception as exc:
        report.error = str(exc)
        emit(f"ошибка: {exc}")
        log.exception("setup-ml failed")
    return report


def warmup_models(settings=None, *, emit: LogFn | None = None) -> None:
    """Download/load sentiment + category encoders once."""
    from fast_parser.ml_cache import ensure_ml_cache
    from fast_parser.pipeline.ml_models import category_encoder, sentiment_model

    ensure_ml_cache(settings)
    sent = _sentiment_name(settings)
    cat = _category_name(settings)
    if emit:
        emit(f"прогрев тональности: {sent}")
    sentiment_model(sent).predict(["Проверка тональности новостного текста."])
    if emit:
        emit(f"прогрев рубрик: {cat}")
    category_encoder(cat).embed(["Проверка эмбеддинга заголовка новости."])


def model_cached(model_id: str) -> bool:
    slug = "models--" + model_id.replace("/", "--")
    roots: list[Path] = []
    try:
        from fast_parser.ml_cache import default_hf_home

        roots.append(default_hf_home() / "hub")
    except Exception:
        roots.append(Path.home() / ".cache" / "huggingface" / "hub")
    for key in ("HF_HOME", "HF_HUB_CACHE", "TRANSFORMERS_CACHE"):
        raw = os.environ.get(key)
        if not raw:
            continue
        try:
            path = Path(raw)
            if key == "HF_HOME":
                path = path / "hub"
            # Skip roots on missing drives — exists() can raise on some platforms.
            if path.exists():
                roots.append(path)
        except OSError:
            continue
    for root in roots:
        try:
            candidate = root / slug
            if candidate.exists():
                return True
            if root.exists():
                for path in root.glob(f"*{model_id.split('/')[-1]}*"):
                    if path.is_dir():
                        return True
        except OSError:
            continue
    return False


def start_ml_job(settings, *, mode: str | None = None) -> MlJob:
    job = MlJob(id=uuid.uuid4().hex[:12], mode=_resolve_mode(mode), status="queued")
    with _LOCK:
        _JOBS[job.id] = job

    def worker() -> None:
        job.status = "running"
        job.progress = 5

        def emit(line: str) -> None:
            job.log.append(line)
            job.progress = min(95, job.progress + 5)

        try:
            report = setup_ml(settings, mode=job.mode, yes=True, run_process=True, log_fn=emit)
            if report.error:
                job.status = "error"
                job.error = report.error
            else:
                job.status = "done"
                job.progress = 100
        except Exception as exc:
            job.status = "error"
            job.error = str(exc)
        job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    threading.Thread(target=worker, name=f"ml-setup-{job.id}", daemon=True).start()
    return job


def get_ml_job(job_id: str) -> MlJob | None:
    with _LOCK:
        return _JOBS.get(job_id)


def sentiment_status_message(session) -> str | None:
    """Human hint for CLI/web when sentiment is missing."""
    from fast_parser.sentiment_hint import count_without_sentiment

    missing = count_without_sentiment(session)
    if missing <= 0:
        return None
    if not ml_packages_installed():
        return (
            f"Тональность не посчитана ({missing} статей без метки): "
            f"пакеты ML не установлены в этом окружении ({sys.executable}). "
            "Команда: fast-parser setup-ml --cpu --yes"
        )
    return (
        f"Пакеты ML есть, но тональность не посчитана у {missing} статей. "
        "Запустите: fast-parser process"
    )


def _install_torch(mode: str, emit: LogFn) -> None:
    index = TORCH_CUDA_INDEX if mode == "cuda" else TORCH_CPU_INDEX
    emit(f"pip install torch (--index-url {index})")
    _pip(["install", "--upgrade", "torch", "--index-url", index], emit)


def _install_ml_extras(emit: LogFn) -> None:
    root = _find_project_root()
    if root is not None and (root / "pyproject.toml").exists():
        emit(f'pip install -e ".[ml]" из {root}')
        _pip(
            ["install", "-e", ".[ml]", "--upgrade-strategy", "only-if-needed"],
            emit,
            cwd=root,
        )
        return
    emit("pip install transformers numpy (вне editable-проекта)")
    _pip(["install", "--upgrade", "transformers>=4.40", "numpy>=1.26"], emit)


def _pip(args: list[str], emit: LogFn, *, cwd: Path | None = None) -> None:
    cmd = [sys.executable, "-m", "pip", *args]
    emit("$ " + " ".join(cmd))
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.stdout:
        for line in proc.stdout.strip().splitlines()[-20:]:
            emit(line)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
        raise RuntimeError("pip failed:\n" + "\n".join(tail))


def _maybe_process(settings, emit: LogFn) -> int:
    from fast_parser.process import process_pending

    emit("запуск fast-parser process для статей без тональности/рубрики")
    stats = process_pending(settings)
    emit(
        f"process: просмотрено {stats.seen}, с рубрикой {stats.with_category}, "
        f"с тональностью {stats.with_sentiment}"
    )
    return stats.with_sentiment


def _resolve_mode(mode: str | None) -> str:
    if mode in {"cpu", "cuda"}:
        return mode
    return "cuda" if _nvidia_visible() else "cpu"


def _nvidia_visible() -> bool:
    if shutil.which("nvidia-smi") is None:
        return False
    try:
        proc = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return False
    return proc.returncode == 0 and "GPU" in (proc.stdout or "")


def _has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def _detect_venv() -> str | None:
    prefix = Path(sys.prefix)
    if getattr(sys, "base_prefix", sys.prefix) != sys.prefix:
        return str(prefix)
    if os.environ.get("VIRTUAL_ENV"):
        return os.environ["VIRTUAL_ENV"]
    return None


def _package_root() -> str | None:
    try:
        import fast_parser

        return str(Path(fast_parser.__file__).resolve().parent)
    except Exception:
        return None


def _find_project_root() -> Path | None:
    here = Path.cwd()
    for candidate in [here, *here.parents]:
        if (candidate / "pyproject.toml").exists() and (candidate / "src" / "fast_parser").exists():
            return candidate
    pkg = _package_root()
    if pkg:
        root = Path(pkg).parents[1]  # .../src/fast_parser -> repo
        if (root / "pyproject.toml").exists():
            return root
    return None


def _sentiment_name(settings) -> str:
    if settings is None:
        return DEFAULT_SENTIMENT_MODEL
    return str(getattr(getattr(settings.pipeline, "sentiment", None), "model", DEFAULT_SENTIMENT_MODEL))


def _category_name(settings) -> str:
    if settings is None:
        return DEFAULT_CATEGORY_MODEL
    return str(getattr(getattr(settings.pipeline, "category", None), "model", DEFAULT_CATEGORY_MODEL))


def _article_gaps(settings) -> tuple[int, int, int]:
    from sqlalchemy import func, select

    from fast_parser.models import Article
    from fast_parser.service import open_session

    session = open_session(settings)
    try:
        total = int(session.scalar(select(func.count()).select_from(Article)) or 0)
        without_sent = int(
            session.scalar(select(func.count()).select_from(Article).where(Article.sentiment.is_(None))) or 0
        )
        without_event = int(
            session.scalar(select(func.count()).select_from(Article).where(Article.event_id.is_(None))) or 0
        )
        return total, without_sent, without_event
    finally:
        session.close()


def _hint(
    *,
    packages: bool,
    without_sentiment: int,
    sentiment_cached: bool,
    category_cached: bool,
    cache_ok: bool = True,
) -> str:
    if not cache_ok:
        return (
            "Кэш моделей недоступен (часто HF_HOME на несуществующий диск). "
            "Запустите: fast-parser doctor --fix   или сбросьте HF_HOME в PowerShell"
        )
    if not packages:
        return (
            f"ML не установлен в {sys.executable}. "
            "Запустите: fast-parser setup-ml --cpu --yes   (или --cuda)"
        )
    if without_sentiment > 0:
        return f"Пакеты ML есть. Посчитайте тональность: fast-parser process  ({without_sentiment} без метки)"
    if not sentiment_cached or not category_cached:
        return "Пакеты ML есть, модели ещё не в кэше — достаточно: fast-parser setup-ml --yes (прогрев) или process"
    return "ML готов"
