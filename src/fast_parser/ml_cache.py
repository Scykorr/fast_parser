"""Diagnose and repair Hugging Face / torch model cache paths."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

CACHE_ENV_VARS = (
    "HF_HOME",
    "HF_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "SENTENCE_TRANSFORMERS_HOME",
    "TORCH_HOME",
)

DEFAULT_PROJECT_REL = "data/hf_cache"
_APPLIED = False


@dataclass
class CachePathCheck:
    name: str
    path: str | None
    set_in_env: bool
    exists: bool
    creatable: bool
    writable: bool
    free_gb: float | None
    ok: bool
    error: str | None = None
    hint: str | None = None

    def to_public(self) -> dict:
        return asdict(self)


@dataclass
class CacheReport:
    checks: list[CachePathCheck] = field(default_factory=list)
    effective: str | None = None
    project_fallback: str | None = None
    fixed: bool = False
    applied_fallback: bool = False
    hint: str | None = None

    def lines(self) -> list[str]:
        rows: list[str] = []
        for item in self.checks:
            status = "ok" if item.ok else "проблема"
            path = item.path or "—"
            free = f", свободно ~{item.free_gb:.1f} ГБ" if item.free_gb is not None else ""
            rows.append(f"{item.name}: {status} → {path}{free}")
            if item.error:
                rows.append(f"  ошибка: {item.error}")
            if item.hint and not item.ok:
                for line in item.hint.splitlines():
                    rows.append(f"  {line}")
        if self.effective:
            rows.append(f"эффективный кэш: {self.effective}")
        if self.project_fallback:
            rows.append(f"запасной кэш проекта: {self.project_fallback}")
        if self.hint:
            rows.append(f"подсказка: {self.hint}")
        return rows

    def to_public(self) -> dict:
        return {
            "checks": [c.to_public() for c in self.checks],
            "effective": self.effective,
            "project_fallback": self.project_fallback,
            "fixed": self.fixed,
            "applied_fallback": self.applied_fallback,
            "hint": self.hint,
        }


def default_hf_home() -> Path:
    return Path.home() / ".cache" / "huggingface"


def project_root(settings=None) -> Path:
    if settings is not None and getattr(settings, "config_path", None):
        cfg = Path(settings.config_path).resolve()
        # config/settings.yaml → repo root
        if cfg.parent.name == "config":
            return cfg.parent.parent
        return cfg.parent
    cwd = Path.cwd()
    if (cwd / "config" / "settings.yaml").exists() or (cwd / "src" / "fast_parser").exists():
        return cwd
    return cwd


def project_cache_path(settings=None) -> Path:
    rel = DEFAULT_PROJECT_REL
    if settings is not None:
        configured = getattr(getattr(settings, "pipeline", None), "ml_cache", None)
        if configured:
            rel = str(configured)
    path = Path(rel)
    if not path.is_absolute():
        path = project_root(settings) / path
    return path.resolve()


def probe_path(path: Path, *, name: str, set_in_env: bool) -> CachePathCheck:
    error: str | None = None
    exists = False
    creatable = False
    writable = False
    free_gb: float | None = None
    try:
        # Drive letter / root reachable?
        resolved = path.expanduser()
        # On Windows, Path("D:/foo").anchor is "D:\\"; missing drive raises or fails exists.
        parent = resolved if resolved.exists() else _first_existing_parent(resolved)
        if parent is None:
            error = f"диск или корень пути недоступен: {resolved}"
            return CachePathCheck(
                name=name,
                path=str(resolved),
                set_in_env=set_in_env,
                exists=False,
                creatable=False,
                writable=False,
                free_gb=None,
                ok=False,
                error=error,
                hint=_windows_hint(name, str(resolved)) if set_in_env else _generic_hint(str(resolved)),
            )
        try:
            usage = shutil.disk_usage(parent)
            free_gb = usage.free / (1024**3)
        except OSError as exc:
            error = f"не удалось узнать место на диске: {exc}"
            return CachePathCheck(
                name=name,
                path=str(resolved),
                set_in_env=set_in_env,
                exists=False,
                creatable=False,
                writable=False,
                free_gb=None,
                ok=False,
                error=error,
                hint=_windows_hint(name, str(resolved)) if set_in_env else _generic_hint(str(resolved)),
            )

        exists = resolved.exists()
        if not exists:
            try:
                resolved.mkdir(parents=True, exist_ok=True)
                creatable = True
                exists = True
            except OSError as exc:
                error = f"нельзя создать каталог: {exc}"
                return CachePathCheck(
                    name=name,
                    path=str(resolved),
                    set_in_env=set_in_env,
                    exists=False,
                    creatable=False,
                    writable=False,
                    free_gb=free_gb,
                    ok=False,
                    error=error,
                    hint=_windows_hint(name, str(resolved)) if set_in_env else _generic_hint(str(resolved)),
                )
        else:
            creatable = True

        probe = resolved / ".fast_parser_write_probe"
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            writable = True
        except OSError as exc:
            error = f"нет прав на запись: {exc}"
            return CachePathCheck(
                name=name,
                path=str(resolved),
                set_in_env=set_in_env,
                exists=exists,
                creatable=creatable,
                writable=False,
                free_gb=free_gb,
                ok=False,
                error=error,
                hint=_windows_hint(name, str(resolved)) if set_in_env else _generic_hint(str(resolved)),
            )

        if free_gb is not None and free_gb < 0.5:
            error = f"мало места (~{free_gb:.2f} ГБ свободно, нужно ≥0.5 ГБ)"
            return CachePathCheck(
                name=name,
                path=str(resolved),
                set_in_env=set_in_env,
                exists=exists,
                creatable=creatable,
                writable=writable,
                free_gb=free_gb,
                ok=False,
                error=error,
                hint="Освободите место на диске или укажите другой кэш: fast-parser doctor --fix",
            )
        return CachePathCheck(
            name=name,
            path=str(resolved),
            set_in_env=set_in_env,
            exists=exists,
            creatable=creatable,
            writable=writable,
            free_gb=free_gb,
            ok=True,
        )
    except OSError as exc:
        return CachePathCheck(
            name=name,
            path=str(path),
            set_in_env=set_in_env,
            exists=False,
            creatable=False,
            writable=False,
            free_gb=None,
            ok=False,
            error=str(exc),
            hint=_windows_hint(name, str(path)) if set_in_env else _generic_hint(str(path)),
        )


def inspect_caches(settings=None) -> CacheReport:
    checks: list[CachePathCheck] = []
    for var in CACHE_ENV_VARS:
        raw = os.environ.get(var)
        if raw:
            checks.append(probe_path(Path(raw), name=var, set_in_env=True))
        else:
            checks.append(
                CachePathCheck(
                    name=var,
                    path=None,
                    set_in_env=False,
                    exists=False,
                    creatable=False,
                    writable=False,
                    free_gb=None,
                    ok=True,  # unset is fine
                    error=None,
                    hint=None,
                )
            )
    default = default_hf_home()
    checks.append(probe_path(default, name="default (~/.cache/huggingface)", set_in_env=False))

    project = project_cache_path(settings)
    project_check = probe_path(project, name="project (pipeline.ml_cache)", set_in_env=False)
    checks.append(project_check)

    broken = [c for c in checks if c.set_in_env and not c.ok]
    default_ok = next(c for c in checks if c.name.startswith("default")).ok
    effective = _effective_cache_path()
    effective_check = probe_path(Path(effective), name="effective", set_in_env=False)

    hint = None
    if broken:
        names = ", ".join(c.name for c in broken)
        hint = (
            f"Переменные {names} указывают на недоступный путь. "
            "В текущей сессии PowerShell: Remove-Item Env:HF_HOME "
            "(и остальные HF_*/TRANSFORMERS_*/TORCH_HOME). "
            "Постоянно: [Environment]::SetEnvironmentVariable('HF_HOME',$null,'User') "
            "или setx (осторожно). Либо: fast-parser doctor --fix — пропишет "
            f"pipeline.ml_cache в конфиг ({project})."
        )
    elif not effective_check.ok:
        hint = (
            f"Эффективный кэш недоступен ({effective}). "
            f"Запустите: fast-parser doctor --fix → {project}"
        )
    elif not default_ok and not project_check.ok:
        hint = "Ни дефолтный, ни проектный кэш недоступны — проверьте права диска."
    else:
        hint = "Кэш моделей доступен"

    return CacheReport(
        checks=checks,
        effective=effective,
        project_fallback=str(project),
        hint=hint,
    )


def ensure_ml_cache(settings=None, *, force_project: bool = False) -> CacheReport:
    """Make sure HF/torch env points at a writable cache for this process."""
    global _APPLIED
    report = inspect_caches(settings)
    project = project_cache_path(settings)
    configured = None
    if settings is not None:
        configured = getattr(getattr(settings, "pipeline", None), "ml_cache", None)

    need_fallback = force_project or bool(configured)
    broken_env = [c for c in report.checks if c.set_in_env and not c.ok]
    effective = Path(report.effective or default_hf_home())
    effective_ok = probe_path(effective, name="effective", set_in_env=False).ok

    if broken_env or not effective_ok or need_fallback:
        target = project
        check = probe_path(target, name="project", set_in_env=False)
        if not check.ok:
            # last resort: system temp
            target = Path(tempfile.gettempdir()) / "fast_parser_hf_cache"
            check = probe_path(target, name="temp", set_in_env=False)
        if check.ok:
            bad = ", ".join(c.name for c in broken_env) if broken_env else str(effective)
            if broken_env or not effective_ok:
                log.warning(
                    "Кэш моделей недоступен (%s). Для этого процесса используем %s. "
                    "Исправление навсегда: fast-parser doctor --fix "
                    "или сбросьте переменные HF_HOME / TRANSFORMERS_CACHE в Windows.",
                    bad,
                    target,
                )
            _apply_cache_env(target)
            report.applied_fallback = True
            report.effective = str(target)
            report.hint = (
                f"Для текущего процесса кэш → {target}. "
                "Чтобы закрепить в конфиге: fast-parser doctor --fix"
            )
            _APPLIED = True
        else:
            report.hint = (
                f"Не удалось подобрать рабочий кэш (проект {project}, temp тоже недоступен). "
                + (report.hint or "")
            )
    elif configured and not _APPLIED:
        _apply_cache_env(project)
        report.applied_fallback = True
        report.effective = str(project)
        _APPLIED = True
    return report


def fix_project_cache(settings) -> CacheReport:
    """Write pipeline.ml_cache into settings.yaml and apply for this process."""
    target = project_cache_path(settings)
    # Prefer explicit default relative path under project root
    if settings is not None:
        configured = getattr(getattr(settings, "pipeline", None), "ml_cache", None)
        if not configured:
            target = (project_root(settings) / DEFAULT_PROJECT_REL).resolve()
    check = probe_path(target, name="project", set_in_env=False)
    if not check.ok:
        report = inspect_caches(settings)
        report.hint = f"Не удалось создать кэш {target}: {check.error}"
        return report

    rel = DEFAULT_PROJECT_REL
    try:
        rel = str(target.relative_to(project_root(settings)))
    except ValueError:
        rel = str(target)

    _write_ml_cache_setting(settings, rel)
    if settings is not None:
        settings.pipeline.ml_cache = rel
    _apply_cache_env(target)
    report = inspect_caches(settings)
    report.fixed = True
    report.applied_fallback = True
    report.effective = str(target)
    report.project_fallback = str(target)
    report.hint = (
        f"В конфиг записано pipeline.ml_cache: {rel}. "
        f"Для текущего процесса HF_HOME={target}. "
        "Системные переменные Windows не менялись."
    )
    return report


def windows_fix_commands(var: str = "HF_HOME") -> str:
    return _windows_hint(var, f"%{var}%")


def _apply_cache_env(target: Path) -> None:
    target = target.resolve()
    target.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(target)
    # Hub lives under HF_HOME/hub by default; clear overrides that pointed at bad disks.
    for var in ("HF_HUB_CACHE", "TRANSFORMERS_CACHE", "SENTENCE_TRANSFORMERS_HOME"):
        if var in os.environ:
            probe = probe_path(Path(os.environ[var]), name=var, set_in_env=True)
            if not probe.ok:
                del os.environ[var]
    torch_home = target / "torch"
    if "TORCH_HOME" in os.environ:
        probe = probe_path(Path(os.environ["TORCH_HOME"]), name="TORCH_HOME", set_in_env=True)
        if not probe.ok:
            os.environ["TORCH_HOME"] = str(torch_home)
    # transformers still honours TRANSFORMERS_CACHE; leave unset so HF_HOME wins.


def _effective_cache_path() -> str:
    if os.environ.get("HF_HUB_CACHE"):
        return os.environ["HF_HUB_CACHE"]
    if os.environ.get("TRANSFORMERS_CACHE"):
        return os.environ["TRANSFORMERS_CACHE"]
    if os.environ.get("HF_HOME"):
        return str(Path(os.environ["HF_HOME"]) / "hub")
    return str(default_hf_home() / "hub")


def _first_existing_parent(path: Path) -> Path | None:
    current = path
    # Limit walk so we don't spin forever
    for _ in range(32):
        try:
            if current.exists():
                return current
        except OSError:
            return None
        if current.parent == current:
            # root — try existence of anchor
            try:
                if Path(current.anchor).exists():
                    return Path(current.anchor)
            except OSError:
                return None
            return None
        current = current.parent
    return None


def _write_ml_cache_setting(settings, rel: str) -> None:
    config_path = Path(settings.config_path)
    raw: dict = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    pipeline = raw.get("pipeline")
    if not isinstance(pipeline, dict):
        pipeline = {}
        raw["pipeline"] = pipeline
    pipeline["ml_cache"] = rel
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _windows_hint(var: str, path: str) -> str:
    if sys.platform.startswith("win"):
        return (
            f"Путь {path} недоступен (часто несуществующий диск вроде D:). "
            f"Сейчас в PowerShell: Remove-Item Env:{var}\n"
            f"Постоянно для пользователя: "
            f"[Environment]::SetEnvironmentVariable('{var}',$null,'User')\n"
            f"Или задайте рабочий путь: "
            f"[Environment]::SetEnvironmentVariable('{var}','C:\\Caches\\huggingface','User')\n"
            "Без правки системы: fast-parser doctor --fix "
            "(пропишет pipeline.ml_cache: data/hf_cache в конфиг проекта)."
        )
    return (
        f"Путь {path} недоступен. Сбросьте {var} в текущей оболочке "
        f"(unset {var}) или выполните: fast-parser doctor --fix"
    )


def _generic_hint(path: str) -> str:
    return (
        f"Каталог {path} недоступен. "
        "Запустите: fast-parser doctor --fix — кэш внутри проекта (data/hf_cache)."
    )
