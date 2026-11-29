"""Background Excel/CSV export jobs with progress and a recent-files list."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fast_parser.config import AppSettings
from fast_parser.export_xlsx import count_filtered_articles, export_filename, export_xlsx
from fast_parser.search_filters import ArticleFilters
from fast_parser.service import open_session

log = logging.getLogger(__name__)

SYNC_ROW_THRESHOLD = 3_000
_LOCK = threading.Lock()
_JOBS: dict[str, "ExportJob"] = {}


@dataclass
class ExportJob:
    id: str
    status: str = "queued"  # queued | running | done | error
    rows_total: int = 0
    rows_done: int = 0
    progress: int = 0
    filename: str = ""
    path: str = ""
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    finished_at: str | None = None
    format: str = "xlsx"
    include_text: bool = True
    filters: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        return asdict(self)


def exports_dir(settings: AppSettings) -> Path:
    base = Path(settings.config_path).resolve().parent.parent
    path = base / "data" / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_recent_exports(settings: AppSettings, *, limit: int = 20) -> list[dict]:
    folder = exports_dir(settings)
    index_path = folder / "index.json"
    if not index_path.exists():
        # Fall back to scanning files.
        items = []
        for path in sorted(folder.glob("export_*.*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if path.suffix.lower() not in {".xlsx", ".csv"}:
                continue
            items.append(
                {
                    "filename": path.name,
                    "bytes": path.stat().st_size,
                    "mtime": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                }
            )
            if len(items) >= limit:
                break
        return items
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(payload, list):
        return []
    return payload[:limit]


def remember_export(settings: AppSettings, *, filename: str, path: Path, rows: int, filters: dict) -> None:
    folder = exports_dir(settings)
    index_path = folder / "index.json"
    entry = {
        "filename": filename,
        "path": str(path),
        "bytes": path.stat().st_size if path.exists() else 0,
        "rows": rows,
        "filters": filters,
        "mtime": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with _LOCK:
        items = []
        if index_path.exists():
            try:
                items = json.loads(index_path.read_text(encoding="utf-8"))
            except Exception:
                items = []
        if not isinstance(items, list):
            items = []
        items = [entry] + [item for item in items if item.get("filename") != filename]
        index_path.write_text(json.dumps(items[:50], ensure_ascii=False, indent=2), encoding="utf-8")


def get_job(job_id: str) -> ExportJob | None:
    with _LOCK:
        return _JOBS.get(job_id)


def start_export_job(
    settings: AppSettings,
    *,
    filters: ArticleFilters,
    fmt: str = "xlsx",
    include_text: bool = True,
    also_csv: bool = False,
) -> ExportJob:
    job_id = uuid.uuid4().hex[:12]
    filename = export_filename(filters, fmt=fmt)
    path = exports_dir(settings) / filename
    # Avoid clobbering an existing file with the same filters.
    if path.exists():
        path = exports_dir(settings) / f"{path.stem}_{job_id}{path.suffix}"
        filename = path.name
    job = ExportJob(
        id=job_id,
        filename=filename,
        path=str(path),
        format=fmt,
        include_text=include_text,
        filters=filters.to_query(),
    )
    with _LOCK:
        _JOBS[job_id] = job

    def worker() -> None:
        session = open_session(settings)
        try:
            job.status = "running"
            job.rows_total = count_filtered_articles(session, filters)
            def on_progress(done: int) -> None:
                job.rows_done = done
                total = max(job.rows_total, 1)
                job.progress = min(99, int(100 * done / total))

            report = export_xlsx(
                session,
                out=path,
                filters=filters,
                also_csv=also_csv and fmt == "xlsx",
                include_text=include_text,
                fmt=fmt,
                progress_callback=on_progress,
            )
            job.rows_done = report.rows
            job.rows_total = report.rows
            job.progress = 100
            job.status = "done"
            job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            remember_export(
                settings,
                filename=filename,
                path=path,
                rows=report.rows,
                filters=filters.to_query(),
            )
        except Exception as exc:
            log.exception("export job %s failed", job_id)
            job.status = "error"
            job.error = str(exc)
            job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        finally:
            session.close()

    thread = threading.Thread(target=worker, name=f"export-{job_id}", daemon=True)
    thread.start()
    return job


def run_export_sync(
    settings: AppSettings,
    *,
    filters: ArticleFilters,
    fmt: str = "xlsx",
    include_text: bool = True,
    also_csv: bool = False,
) -> tuple[Path, int]:
    filename = export_filename(filters, fmt=fmt)
    path = exports_dir(settings) / filename
    if path.exists():
        path = exports_dir(settings) / f"{path.stem}_{uuid.uuid4().hex[:6]}{path.suffix}"
        filename = path.name
    session = open_session(settings)
    try:
        report = export_xlsx(
            session,
            out=path,
            filters=filters,
            also_csv=also_csv and fmt == "xlsx",
            include_text=include_text,
            fmt=fmt,
        )
    finally:
        session.close()
    remember_export(settings, filename=filename, path=path, rows=report.rows, filters=filters.to_query())
    return path, report.rows
