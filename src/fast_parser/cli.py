from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from fast_parser import __version__
from fast_parser.config import AppSettings, load_settings
from fast_parser.logging_setup import setup_logging
from fast_parser.service import RunStats, open_session, run_once
from fast_parser.storage import StatsSnapshot, iter_export_dicts, snapshot


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        setup_logging(settings.logging.level)
        if args.command in {"run", "collect"}:
            from fast_parser.collect_run import collect

            since = getattr(args, "since", None)
            interactive = sys.stdin.isatty() and since is None
            try:
                report = collect(
                    settings,
                    since=since,
                    interactive=interactive,
                    use_lock=True,
                    export_rag=getattr(args, "export_rag", None),
                )
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            except RuntimeError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(format_run(report.stats))
            if report.since:
                print(f"  since: {report.since.isoformat()} (RSS — только последние N записей ленты)")
            if report.stats.items_skipped_before_since:
                print(f"  отфильтровано раньше since: {report.stats.items_skipped_before_since}")
            if report.export_chunks:
                print(f"  export-rag: +{report.export_chunks} чанков")
            return 0
        if args.command == "schedule":
            from fast_parser.collect_run import run_schedule_loop

            return run_schedule_loop(
                settings,
                every=args.every,
                once=bool(getattr(args, "once", False)),
            )
        if args.command == "fulltext":
            from datetime import date as date_cls
            from datetime import datetime as datetime_cls

            from fast_parser.rss.fulltext import run_fulltext

            since = None
            if getattr(args, "since", None):
                raw = args.since
                since = (
                    datetime_cls.fromisoformat(raw)
                    if "T" in raw
                    else date_cls.fromisoformat(raw)
                )
            report = run_fulltext(
                settings,
                retry_failed=bool(getattr(args, "retry_failed", False)),
                since=since,
                source_id=getattr(args, "source", None),
                limit=getattr(args, "limit", None),
            )
            print(
                "Полный текст\n"
                f"  ок {report.ok}, ошибки {report.failed}, пропущено {report.skipped}, "
                f"в очереди {report.remaining}, доменов на паузе {report.breaker_domains}"
                + (f", переразмечено {report.reprocessed}" if report.reprocessed else "")
            )
            for domain in report.opened:
                print(f"  пауза: {domain}")
            return 0
        if args.command == "telegram":
            return _telegram(settings, args)
        if args.command == "vk":
            return _vk(settings, args)
        if args.command == "loop":
            interval = args.interval if args.interval is not None else settings.loop.interval_seconds
            if interval < 1:
                print("Интервал должен быть не меньше 1 секунды", file=sys.stderr)
                return 2
            return run_loop(settings, interval)
        if args.command == "stats":
            print(format_stats(_stats(settings)))
            return 0
        if args.command == "export":
            count = export_jsonl(settings, args.out)
            print(f"Записано статей: {count} → {args.out}")
            return 0
        if args.command == "export-xlsx":
            from fast_parser.export_xlsx import export_xlsx
            from fast_parser.search_filters import parse_filters

            session = open_session(settings)
            try:
                limit = getattr(args, "limit", None)
                if limit is None or int(limit) == 0:
                    # argparse default 0 / omitted → no cap
                    limit = 10**9
                elif int(limit) < 0:
                    print(
                        "Ошибка: --limit должен быть целым числом больше нуля "
                        "(или 0 / без флага = все по фильтрам).",
                        file=sys.stderr,
                    )
                    return 2
                else:
                    limit = int(limit)
                filters = parse_filters(_search_raw(args), limit=limit)
                if getattr(args, "fake_view", None):
                    filters.fake_view = args.fake_view
                order = getattr(args, "order", None) or "date"
                filters.sort = "risk" if order == "risk" else "date"
                roles = getattr(args, "role", None) or []
                if roles:
                    filters.roles = [item for item in roles if item in {"media", "authority", "public"}]
                fmt = "csv" if getattr(args, "format", "xlsx") == "csv" else "xlsx"
                include_text = not bool(getattr(args, "no_text", False))
                report = export_xlsx(
                    session,
                    out=args.out,
                    filters=filters,
                    also_csv=bool(args.also_csv),
                    include_text=include_text,
                    fmt=fmt,
                    measure_memory=bool(getattr(args, "bench", False)),
                )
            finally:
                session.close()
            print(report.summary())
            return 0
        if args.command == "export-rag":
            from fast_parser.rag import export_rag
            from fast_parser.search_filters import parse_filters

            session = open_session(settings)
            try:
                filters = parse_filters(_search_raw(args), limit=10**9)
                if getattr(args, "fake_view", None):
                    filters.fake_view = args.fake_view
                report = export_rag(
                    session,
                    out=args.out,
                    filters=filters,
                    incremental=args.incremental,
                    chunk_size=args.chunk_size,
                    chunk_overlap=args.chunk_overlap,
                    embeddings=args.embeddings,
                    embed_model=args.embed_model,
                    state_path=args.state,
                )
            finally:
                session.close()
            print(report.summary())
            return 0
        if args.command == "ask":
            from fast_parser.rag import ask as ask_chunks

            result = ask_chunks(
                chunks_path=args.chunks,
                question=args.question,
                top_k=args.top_k,
                ollama=args.ollama,
                ollama_url=args.ollama_url,
                ollama_model=args.ollama_model,
                embed_model=args.embed_model,
            )
            print(result.summary())
            return 0
        if args.command == "web":
            return run_web(
                settings,
                host=args.host,
                port=args.port,
                open_browser=not bool(getattr(args, "no_browser", False)),
            )
        if args.command == "doctor":
            from fast_parser.ml_setup import doctor

            report = doctor(settings, fix=bool(getattr(args, "fix", False)))
            print(report.summary())
            return 0 if report.cache_ok or getattr(args, "fix", False) else 1
        if args.command == "setup-ml":
            from fast_parser.ml_setup import setup_ml

            mode = None
            if getattr(args, "cuda", False):
                mode = "cuda"
            elif getattr(args, "cpu", False):
                mode = "cpu"
            report = setup_ml(
                settings,
                mode=mode,
                yes=bool(getattr(args, "yes", False)),
                run_process=not bool(getattr(args, "no_process", False)),
            )
            print(report.summary())
            return 0 if not report.error else 2
        if args.command == "cluster":
            from datetime import date as date_cls
            from datetime import datetime as datetime_cls

            from fast_parser.cluster import (
                event_stats,
                evaluate_pairs,
                run_clustering,
                settings_from_app,
            )

            cfg = settings_from_app(settings)
            if getattr(args, "threshold", None) is not None:
                cfg.threshold = float(args.threshold)
                cfg.threshold_lexical = float(args.threshold)
            if getattr(args, "window_hours", None) is not None:
                cfg.window_hours = int(args.window_hours)
            if getattr(args, "no_embeddings", False):
                cfg.use_embeddings = False
            since = None
            if getattr(args, "since", None):
                raw = args.since
                since = (
                    datetime_cls.fromisoformat(raw)
                    if "T" in raw
                    else date_cls.fromisoformat(raw)
                )
            session = open_session(settings)
            try:
                if getattr(args, "stats_only", False):
                    stats = event_stats(session)
                    print(
                        f"События: {stats['events']}, с ≥2 источниками "
                        f"{stats['multi_source_events']} ({stats['share_multi'] * 100:.1f}%), "
                        f"средний размер {stats['mean_sources']:.2f}"
                    )
                else:
                    before = event_stats(session) if getattr(args, "rebuild", False) else None
                    report = run_clustering(
                        session,
                        cfg=cfg,
                        rebuild=bool(getattr(args, "rebuild", False)),
                        since=since,
                        only_missing=not bool(getattr(args, "rebuild", False)),
                    )
                    if before is not None:
                        print(
                            f"До: событий {before['events']}, ≥2 ист. {before['multi_source_events']} "
                            f"({before['share_multi'] * 100:.1f}%), средний размер {before['mean_sources']:.2f}"
                        )
                    print(report.summary())
            finally:
                session.close()
            if getattr(args, "eval", None):
                print(evaluate_pairs(Path(args.eval), cfg=cfg)["summary"])
            return 0
        if args.command == "process":
            from fast_parser.process import process_pending

            result = process_pending(settings, limit=args.limit, all_articles=args.all)
            print(
                "Разметка завершена\n"
                f"  просмотрено {result.seen}, с рубрикой {result.with_category}, "
                f"с тональностью {result.with_sentiment}, готовы {result.completed}"
            )
            if not _ml_installed():
                from fast_parser.sentiment_hint import sentiment_hint_text

                print(f"  {sentiment_hint_text()}")
            from fast_parser.cluster import run_clustering, settings_from_app

            cluster_cfg = settings_from_app(settings)
            if cluster_cfg.enabled:
                session = open_session(settings)
                try:
                    creport = run_clustering(session, cfg=cluster_cfg, only_missing=True)
                finally:
                    session.close()
                print(f"  {creport.summary()}")
            from fast_parser.credibility import refresh_risk, weights_from_settings

            weights = weights_from_settings(settings)
            if args.risk_threshold is not None:
                weights.threshold = float(args.risk_threshold)
            if args.risk_threshold_review is not None:
                weights.threshold_review = float(args.risk_threshold_review)
            session = open_session(settings)
            try:
                changed = refresh_risk(session, weights=weights)
            finally:
                session.close()
            print(
                f"  риск пересчитан, изменено {changed} "
                f"(possible ≥ {weights.threshold}, review ≥ {weights.threshold_review})"
            )
            return 0
        if args.command == "search":
            from fast_parser.search_filters import parse_filters
            from fast_parser.web.queries import search_articles

            session = open_session(settings)
            try:
                filters = parse_filters(_search_raw(args), limit=args.limit)
                rows, total = search_articles(session, filters)
            finally:
                session.close()
            print(f"Найдено: {total}")
            for article, source in rows:
                stamp = article.published_at.date().isoformat() if article.published_at else "—"
                print(f"{stamp}  {source.name}  {article.title}")
            return 0
        if args.command == "archive":
            from datetime import date as date_cls

            from fast_parser.archive import export_before

            session = open_session(settings)
            try:
                written = export_before(
                    session,
                    before=date_cls.fromisoformat(args.before),
                    out_dir=args.out,
                    drop=args.drop,
                )
            finally:
                session.close()
            print(f"Файлов: {len(written)}")
            for path in written:
                print(f"  {path}")
            return 0
        if args.command == "migrate-sqlite":
            from fast_parser.migrate_sqlite import migrate_sqlite

            session = open_session(settings)
            try:
                stats = migrate_sqlite(args.sqlite, session)
            finally:
                session.close()
            print(f"Источники: {stats.sources}, ленты: {stats.feeds}, статьи: {stats.articles}")
            return 0
        if args.command == "bench":
            from fast_parser.bench import measure

            report = measure(rows=args.rows, postgres_url=args.postgres, workdir=args.out)
            print(report)
            return 0
        if args.command == "eval":
            set_path = Path(args.set)
            if set_path.exists():
                from fast_parser.evaluate import format_report, load_labels, score_dataset

                rows = load_labels(set_path)
                keyword, _, _, _ = score_dataset(settings, rows, use_embeddings=False)
                settings.pipeline.category.use_head = False
                settings.pipeline.sentiment.use_head = False
                baseline, baseline_sentiment, _, _ = score_dataset(settings, rows, use_embeddings=True)
                settings.pipeline.category.use_head = True
                settings.pipeline.sentiment.use_head = True
                _, _, held_out_category, held_out_sentiment = score_dataset(settings, rows, use_embeddings=True)
                print(
                    format_report(
                        keyword,
                        baseline if _ml_installed() else None,
                        baseline_sentiment,
                        held_out_category,
                        held_out_sentiment,
                    )
                )
            elif not args.risk and not getattr(args, "cluster", None):
                print(f"Файл разметки не найден: {set_path}", file=sys.stderr)
                return 2
            if args.risk:
                from fast_parser.credibility import evaluate_risk_file, weights_from_settings

                weights = weights_from_settings(settings)
                if args.risk_threshold is not None:
                    weights.threshold = float(args.risk_threshold)
                if args.risk_threshold_review is not None:
                    weights.threshold_review = float(args.risk_threshold_review)
                print(evaluate_risk_file(args.risk, weights=weights))
            if getattr(args, "cluster", None):
                from fast_parser.cluster import evaluate_pairs, settings_from_app

                cfg = settings_from_app(settings)
                cfg.use_embeddings = False  # eval pairs stay comparable without ml
                print(evaluate_pairs(Path(args.cluster), cfg=cfg)["summary"])
            return 0
        if args.command == "digest":
            from datetime import date as date_cls

            from fast_parser.digest import (
                build_digest,
                digest_filename,
                render_html,
                render_markdown,
                write_digest,
            )

            day = date_cls.fromisoformat(args.date) if args.date else None
            session = open_session(settings)
            try:
                report = build_digest(
                    session,
                    day=day,
                    region=args.region,
                    category=args.category,
                    query=args.query,
                    ollama=bool(args.ollama),
                    ollama_url=args.ollama_url,
                    ollama_model=args.ollama_model,
                )
            finally:
                session.close()
            fmt = args.format
            text = render_html(report) if fmt == "html" else render_markdown(report)
            if args.out:
                path = write_digest(report, Path(args.out), fmt=fmt)
                print(f"Сводка → {path}")
            else:
                print(text, end="" if text.endswith("\n") else "\n")
            if args.save:
                out_dir = Path(args.save)
                if not out_dir.is_absolute():
                    out_dir = Path(settings.config_path).resolve().parent.parent / out_dir
                path = write_digest(report, out_dir / digest_filename(report, fmt=fmt), fmt=fmt)
                print(f"Сохранено: {path}", file=sys.stderr if not args.out else sys.stdout)
            return 0
        if args.command == "sources":
            return _sources_command(settings, args)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nОстановлено")
        return 130
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    parser.error(f"неизвестная команда: {args.command}")
    return 2


def run_loop(settings: AppSettings, interval: int) -> int:
    print(f"Цикл сбора каждые {interval} с. Остановка: Ctrl+C.")
    while True:
        started = time.monotonic()
        try:
            print(format_run(run_once(settings)))
        except KeyboardInterrupt:
            print("\nОстановлено")
            return 130
        except Exception:
            import logging

            logging.getLogger(__name__).exception("прогон завершился с ошибкой, следующий по расписанию")
        remaining = interval - (time.monotonic() - started)
        if remaining > 0:
            try:
                time.sleep(remaining)
            except KeyboardInterrupt:
                print("\nОстановлено")
                return 130


def open_browser(url: str) -> bool:
    """Single entry point for opening the UI in a browser (patchable in tests)."""
    from fast_parser.browser_open import default_webbrowser_open

    return default_webbrowser_open(url)


def _safe_print(*args, **kwargs) -> None:
    """Print that survives Windows consoles without UTF-8 (cp1252)."""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        stream = kwargs.get("file", sys.stdout)
        text = " ".join(str(a) for a in args) + kwargs.get("end", "\n")
        encoding = getattr(stream, "encoding", None) or "utf-8"
        raw = text.encode(encoding, errors="replace")
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            buf.write(raw)
            if kwargs.get("flush"):
                buf.flush()
        else:
            stream.write(raw.decode(encoding, errors="replace"))


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def run_web(
    settings: AppSettings,
    *,
    host: str | None,
    port: int | None,
    open_browser: bool = True,
    browser_opener=None,
) -> int:
    """Start the UI: wait until /api/health is 200, then open the browser once."""
    import threading

    import uvicorn

    from fast_parser.browser_open import (
        health_status,
        mark_listen,
        open_browser_once,
        wait_http_ready,
    )
    from fast_parser.web.app import create_app
    from fast_parser.web_startup import (
        fail_startup,
        get_startup,
        reset_startup,
        set_stage,
        write_splash_file,
    )

    _configure_stdio_utf8()

    # Windows ProactorEventLoop has historically raced listen vs accept; prefer Selector.
    if sys.platform == "win32":
        try:
            import asyncio

            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
        except Exception:
            pass

    bind_host = host or settings.web.host
    bind_port = port if port is not None else settings.web.port
    display_host = "127.0.0.1" if bind_host in {"0.0.0.0", "::"} else bind_host
    url = f"http://{display_host}:{bind_port}/"
    loading_url = f"http://{display_host}:{bind_port}/loading"
    config_path = Path(settings.config_path)

    if _probe_our_web(bind_host, bind_port):
        _safe_print(
            f"Уже запущен: {url}" + (" — открою одну вкладку." if open_browser else "."),
            flush=True,
        )
        if open_browser:
            open_browser_once(
                url,
                opener=browser_opener,
                config_path=config_path,
                reason="reuse",
            )
        return 0

    if _port_busy(bind_host, bind_port):
        _safe_print(
            f"Порт {bind_port} занят другим процессом.\n"
            f"Смените web.port в config/settings.yaml или остановите процесс.\n"
            f"Подсказка: fast-parser doctor",
            file=sys.stderr,
        )
        return 2

    reset_startup()
    set_stage("server", "Запуск сервера…")

    # Splash file for manual debugging only — never auto-open (CORS + extra tabs).
    splash_dir = config_path.resolve().parent.parent / "data"
    try:
        splash = write_splash_file(display_host, bind_port, directory=splash_dir)
        _safe_print(f"Splash-файл (не открывается сам): {splash}", flush=True)
    except Exception as exc:
        _safe_print(f"Не удалось записать splash: {exc}", file=sys.stderr)

    _safe_print(f"Веб-интерфейс: {url}", flush=True)
    _safe_print(f"pid={os.getpid()} — браузер откроется один раз после /api/health=200", flush=True)

    app = create_app(settings, eager=False)
    # Explicitly no reload / no workers — those would re-run startup and open again.
    config = uvicorn.Config(
        app,
        host=bind_host,
        port=bind_port,
        log_level="info",
        reload=False,
        workers=1,
        loop="asyncio",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()

    if not _wait_port(bind_host, bind_port, timeout=45.0):
        fail_startup(
            f"Сервер не начал слушать {bind_host}:{bind_port}",
            hint="Проверьте firewall и <code>fast-parser doctor</code>",
        )
        server.should_exit = True
        return 2
    mark_listen()
    set_stage("server", "Сервер слушает порт…")

    # TCP accept ≠ HTTP ready (Windows/Chrome race). Wait for real /api/health.
    if not wait_http_ready(display_host, bind_port, timeout=45.0):
        fail_startup(
            f"Сервер слушает {bind_host}:{bind_port}, но /api/health не ответил 200",
            hint="Проверьте логи и <code>fast-parser doctor</code>",
        )
        server.should_exit = True
        return 2

    if open_browser:
        status = health_status(display_host, bind_port)
        target = url if status == "ok" else loading_url
        try:
            open_browser_once(
                target,
                opener=browser_opener,
                config_path=config_path,
                reason="cold-start",
            )
        except Exception as exc:
            _safe_print(f"Не удалось открыть браузер: {exc}", file=sys.stderr)

    # CI smoke: exit right after the single browser open (used by start.bat live check).
    if os.environ.get("FAST_PARSER_WEB_SMOKE_EXIT") == "1":
        server.should_exit = True
        thread.join(timeout=10)
        return 0 if server.started else 1

    try:
        while thread.is_alive():
            thread.join(0.5)
            if get_startup().error and not get_startup().ready:
                pass
    except KeyboardInterrupt:
        _safe_print("\nОстановлено")
        server.should_exit = True
        thread.join(timeout=5)
        return 130
    return 0 if server.started else 1


def _probe_our_web(host: str, port: int) -> bool:
    """True if an already-running fast_parser answers /api/health (single attempt)."""
    from fast_parser.browser_open import health_status

    target = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    return health_status(target, port) in {"ok", "starting"}


def _port_busy(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        try:
            return sock.connect_ex((host if host != "0.0.0.0" else "127.0.0.1", port)) == 0
        except OSError:
            return False


def _wait_port(host: str, port: int, *, timeout: float) -> bool:
    import socket

    target = host if host != "0.0.0.0" else "127.0.0.1"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            try:
                if sock.connect_ex((target, port)) == 0:
                    return True
            except OSError:
                pass
        time.sleep(0.15)
    return False


def export_jsonl(settings: AppSettings, path: Path) -> int:
    session = open_session(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        with path.open("w", encoding="utf-8") as handle:
            for row in iter_export_dicts(session):
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        return count
    finally:
        session.close()


def _stats(settings: AppSettings) -> StatsSnapshot:
    session = open_session(settings)
    try:
        return snapshot(session)
    finally:
        session.close()


def format_run(stats: RunStats) -> str:
    lines = [
        "Прогон завершён",
        (
            f"  ленты: {stats.feeds_total}, успешно: {stats.feeds_ok}, "
            f"без изменений: {stats.feeds_not_modified}, пустые: {stats.feeds_empty}, "
            f"ошибки: {stats.feeds_error}"
        ),
        (
            f"  записи: получено {stats.items_fetched}, новых {stats.items_new}, "
            f"дублей {stats.items_duplicate}, обновлено {stats.items_updated}"
            + (
                f", раньше since {stats.items_skipped_before_since}"
                if stats.items_skipped_before_since
                else ""
            )
        ),
    ]
    if stats.fulltext_ran:
        lines.append(
            f"  полный текст: ок {stats.fulltext_ok}, ошибки {stats.fulltext_failed}, "
            f"пропущено {stats.fulltext_skipped}, в очереди {stats.fulltext_remaining}, "
            f"доменов на паузе {stats.breaker_domains}"
        )
    if stats.telegram_mode:
        lines.append(
            f"  telegram ({stats.telegram_mode}): каналов {stats.telegram_channels}, "
            f"новых {stats.telegram_new}, пропущено {stats.telegram_skipped}, "
            f"дублей {stats.telegram_duplicate}, ошибок {stats.telegram_errors}"
        )
    if stats.vk_mode:
        lines.append(
            f"  vk ({stats.vk_mode}): сообществ {stats.vk_communities}, "
            f"новых {stats.vk_new}, пропущено {stats.vk_skipped}, "
            f"дублей {stats.vk_duplicate}, ошибок {stats.vk_errors}"
        )
    if stats.html_sites or stats.html_new or stats.html_errors:
        lines.append(
            f"  html-сайты: {stats.html_sites}, новых {stats.html_new}, "
            f"пропущено {stats.html_skipped}, дублей {stats.html_duplicate}, "
            f"ошибок {stats.html_errors}"
        )
    if stats.errors:
        lines.append("  ошибки:")
        for url, error in stats.errors[:20]:
            lines.append(f"    - {url}: {error}")
        extra = len(stats.errors) - 20
        if extra > 0:
            lines.append(f"    … и ещё {extra}")
    return "\n".join(lines)


def format_stats(stats: StatsSnapshot) -> str:
    lines = [
        (
            f"Источники: {stats.sources} "
            f"(федеральные: {stats.federal_sources}, региональные: {stats.regional_sources}, "
            f"субъектов: {stats.regions_covered})"
        ),
        f"Ленты: {stats.feeds} (в сборе: {stats.feeds_enabled})",
        f"Telegram-каналы в каталоге: {stats.telegram}",
        f"VK-сообщества в каталоге: {stats.vk}",
        f"Статьи: {stats.articles} (ожидают обработки: {stats.pending})",
        f"Последний успешный опрос ленты: {_ts(stats.last_success_at)}",
        f"Самая свежая публикация: {_ts(stats.newest_published_at)}",
    ]
    if stats.by_district:
        lines.append("По федеральным округам:")
        for item in stats.by_district:
            lines.append(
                f"  {item.federal_district}: регионов {item.regions}, "
                f"источников {item.sources}, статей {item.articles}"
            )
    if stats.by_region:
        lines.append("По регионам:")
        for item in stats.by_region:
            lines.append(
                f"  {item.region_code}  {item.region} ({item.federal_district}): "
                f"источников {item.sources}, статей {item.articles}"
            )
    if stats.recent_errors:
        lines.append("Последние ошибки лент:")
        for url, error in stats.recent_errors:
            lines.append(f"  - {url}: {error}")
    filled = [(source_id, name, count) for source_id, name, count in stats.by_source if count]
    if filled:
        lines.append("Статьи по источникам:")
        for source_id, name, count in filled:
            lines.append(f"  {count:5d}  {name} ({source_id})")
    return "\n".join(lines)


def _search_raw(args) -> dict:
    return {
        "q": args.q,
        "title_q": args.title,
        "body_q": args.body,
        "period": args.period,
        "date_on": args.date_on,
        "date_from": args.date_from,
        "date_to": args.date_to,
        "source_id": args.source or [],
        "source_id_not": args.source_not or [],
        "source_type": args.source_type or [],
        "source_type_not": args.source_type_not or [],
        "source_status": args.source_status or [],
        "official": args.official,
        "region": args.region or [],
        "region_code": args.region_code or [],
        "region_code_not": args.region_code_not or [],
        "federal_district": args.district or [],
        "federal_district_not": args.district_not or [],
        "category": args.category or [],
        "category_not": args.category_not or [],
        "sentiment": args.sentiment or [],
        "sentiment_not": args.sentiment_not or [],
        "channel": args.channel or [],
        "language": args.language or [],
        "pipeline_status": args.status or [],
        "tag": args.tag or [],
        "tag_not": args.tag_not or [],
        "author": args.author or [],
        "domain": args.domain or [],
        "url": args.url,
        "weekday": args.weekday or [],
        "hour": args.hour or [],
        "sentiment_min": args.sentiment_min,
        "sentiment_max": args.sentiment_max,
        "category_confidence_min": args.category_confidence_min,
        "category_confidence_max": args.category_confidence_max,
        "fake_score_min": args.fake_min,
        "fake_score_max": args.fake_max,
        "fake_label": args.fake_label or [],
        "has_fulltext": args.fulltext,
        "text_len_min": args.text_len_min,
        "text_len_max": args.text_len_max,
        "min_cluster_sources": args.min_sources,
        "fuzzy": "true" if args.fuzzy else None,
        "role": getattr(args, "role", None) or [],
        "limit": args.limit if getattr(args, "limit", None) not in (None, 0) else None,
    }


def _telegram(settings: AppSettings, args) -> int:
    from pathlib import Path

    session_file = Path(settings.telegram.session_file)
    if args.telegram_command == "login":
        from fast_parser.telegram.mtproto import login

        try:
            login(session_file)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    settings.telegram.enabled = True
    session = open_session(settings)
    try:
        from fast_parser.telegram.collect import collect_telegram

        stats = collect_telegram(session=session, settings=settings, preview_only=args.preview)
    finally:
        session.close()
    print(
        f"Telegram ({stats.mode}): каналов {stats.channels}, успешно {stats.ok}, "
        f"ошибок {stats.error}, получено {stats.fetched}, новых {stats.new}, "
        f"коротких и рекламы {stats.skipped}, дублей {stats.duplicate}"
    )
    for username, error in stats.errors[:20]:
        print(f"  - {username}: {error}")
    return 0


def _vk(settings: AppSettings, args) -> int:
    settings.vk.enabled = True
    session = open_session(settings)
    try:
        from fast_parser.vk.collect import collect_vk

        stats = collect_vk(
            settings,
            session,
            since=None,
            web_only=bool(getattr(args, "web_only", False)),
        )
    finally:
        session.close()
    print(
        f"VK ({stats.mode}): сообществ {stats.communities}, успешно {stats.ok}, "
        f"ошибок {stats.error}, получено {stats.fetched}, новых {stats.new}, "
        f"коротких и рекламы {stats.skipped}, дублей {stats.duplicate}"
    )
    for label, error in stats.errors[:20]:
        print(f"  - {label}: {error}")
    return 0 if stats.error == 0 else 1


def _ts(value) -> str:
    if value is None:
        return "—"
    return value.isoformat(sep=" ", timespec="seconds")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fast-parser",
        description="Сборщик RSS российских государственных СМИ. При каждом запуске догоняет пропущенное.",
    )
    parser.add_argument("--version", action="version", version=f"fast-parser {__version__}")
    parser.add_argument("--config", type=Path, help="Путь к settings.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="Один прогон (то же, что collect): догон с checkpoint")
    run.add_argument("--since", help="YYYY-MM-DD: не брать новости старше этой даты")
    run.add_argument("--export-rag", action=argparse.BooleanOptionalAction, default=None)
    collect_cmd = sub.add_parser(
        "collect",
        help="Догон с последней точки; на пустой базе нужен --since YYYY-MM-DD",
    )
    collect_cmd.add_argument("--since", help="YYYY-MM-DD: дата начала (обязательна на пустой базе)")
    collect_cmd.add_argument(
        "--export-rag",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="После прогона инкрементально выгрузить чанки RAG",
    )
    schedule = sub.add_parser(
        "schedule",
        help="Долгоживущий цикл сбора по интервалу пользователя (30m, 2h, 1d)",
    )
    schedule.add_argument("--every", help="Интервал: 30m, 2h, 1d или секунды")
    schedule.add_argument("--once", action="store_true", help="Один прогон по расписанию и выход")
    digest = sub.add_parser(
        "digest",
        help="Ежедневная сводка: кластеры, тональность, рубрики, подозрительные (без LLM)",
    )
    digest.add_argument("--date", help="YYYY-MM-DD (по умолчанию вчера до полудня МСК / сегодня после)")
    digest.add_argument("--region", help="Название региона")
    digest.add_argument("--category", help="Рубрика")
    digest.add_argument("--query", help="Текстовый фильтр (как q в ленте)")
    digest.add_argument("--format", choices=["md", "html"], default="md")
    digest.add_argument("--out", type=Path, help="Записать файл md/html")
    digest.add_argument(
        "--save",
        nargs="?",
        const="data/digests",
        default=None,
        help="Также сохранить в каталог (по умолчанию data/digests)",
    )
    digest.add_argument("--ollama", action="store_true", help="Краткий пересказ через локальную Ollama")
    digest.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    digest.add_argument("--ollama-model", default="qwen3:8b")
    fulltext = sub.add_parser("fulltext", help="Догрузить полный текст статей, которые остались в очереди")
    fulltext.add_argument(
        "--retry-failed",
        action="store_true",
        help="Форсировать повтор для failed/pending (сбросить next_at)",
    )
    fulltext.add_argument("--since", help="YYYY-MM-DD или ISO — только статьи не раньше")
    fulltext.add_argument("--source", help="Ограничить source_id")
    fulltext.add_argument("--limit", type=int, default=None, help="Сколько статей взять за запуск")
    telegram = sub.add_parser("telegram", help="Чтение каналов каталога: вход и сбор")
    telegram_sub = telegram.add_subparsers(dest="telegram_command", required=True)
    telegram_sub.add_parser("login", help="Один раз войти в аккаунт и сохранить сессию")
    tg_collect = telegram_sub.add_parser("collect", help="Догон каналов каталога")
    tg_collect.add_argument("--preview", action="store_true", help="Читать публичное превью t.me/s, даже если сессия есть")
    vk = sub.add_parser("vk", help="Стены сообществ VK из каталога (публичный HTML)")
    vk_sub = vk.add_subparsers(dest="vk_command", required=True)
    vk_collect = vk_sub.add_parser(
        "collect",
        help="Догон стен каталога через публичный HTML (по умолчанию без API)",
    )
    vk_collect.add_argument(
        "--web-only",
        action="store_true",
        help="Принудительно только публичный HTML, даже если use_api включён",
    )
    loop = sub.add_parser("loop", help="Повторять сбор, пока процесс запущен (устарело: см. schedule)")
    loop.add_argument("--interval", type=int, default=None, help="Секунды между прогонами")
    sub.add_parser("stats", help="Сводка по локальной базе")
    sources_cmd = sub.add_parser("sources", help="Добавление и управление источниками")
    sources_sub = sources_cmd.add_subparsers(dest="sources_command", required=True)
    src_add = sources_sub.add_parser("add", help="Добавить источник по URL / @каналу")
    src_add.add_argument("url", help="Ссылка на сайт, RSS, t.me/… или vk.com/…")
    src_add.add_argument("--name", default=None)
    src_add.add_argument("--type", dest="source_type", default=None)
    src_add.add_argument("--role", choices=["media", "authority", "public"], default=None)
    src_add.add_argument("--region", default=None)
    src_add.add_argument("--region-code", default=None)
    src_add.add_argument("--district", default=None)
    src_add.add_argument("--id", dest="source_id", default=None)
    src_add.add_argument("--disabled", action="store_true", help="Добавить выключенным")
    src_add.add_argument("--preview-only", action="store_true", help="Только определить тип и показать превью")
    sources_sub.add_parser("list", help="Список источников и покрытие регионов")
    src_enable = sources_sub.add_parser("enable", help="Включить источник")
    src_enable.add_argument("source_id")
    src_disable = sources_sub.add_parser("disable", help="Выключить источник")
    src_disable.add_argument("source_id")
    src_disable.add_argument("--reason", default=None)
    src_remove = sources_sub.add_parser("remove", help="Удалить источник (не возвращается из YAML)")
    src_remove.add_argument("source_id")
    src_remove.add_argument("--delete-articles", action="store_true")
    src_discover = sources_sub.add_parser("discover", help="Полуавтопоиск кандидатов по порталам каталога")
    src_discover.add_argument("--region", dest="region_code", default=None)
    src_discover.add_argument("--limit", type=int, default=15)
    src_discover.add_argument("--add", action="store_true", help="Добавить найденные (выключенными, если без --enable)")
    src_discover.add_argument("--enable", action="store_true", help="Включить при --add")
    sources_sub.add_parser("health", help="Отчёт о работоспособности источников")
    export = sub.add_parser("export", help="Выгрузить статьи в JSONL (текст и метаданные для будущего RAG)")
    export.add_argument("--out", type=Path, required=True, help="Файл .jsonl")
    export_xlsx = sub.add_parser(
        "export-xlsx",
        help="Выгрузить новости в Excel (понятная форма + удобно для обработки)",
    )
    export_xlsx.add_argument("--out", type=Path, required=True, help="Файл .xlsx или .csv")
    export_xlsx.add_argument(
        "--also-csv",
        action="store_true",
        help="Дополнительно UTF-8 BOM CSV рядом с xlsx (для очень больших выгрузок)",
    )
    export_xlsx.add_argument("--format", choices=["xlsx", "csv"], default="xlsx")
    export_xlsx.add_argument("--order", choices=["date", "risk"], default="date", help="Свежие первыми или по риску")
    export_xlsx.add_argument("--role", action="append", choices=["media", "authority", "public"])
    export_xlsx.add_argument("--no-text", action="store_true", help="Не писать полный текст в файл")
    export_xlsx.add_argument(
        "--bench",
        action="store_true",
        help="Замерить время и пик RSS во время выгрузки",
    )
    _add_search_filters(export_xlsx, limit_default=0)
    # --limit from _add_search_filters: 0 / omit = all; positive int = cap after filters.
    export_xlsx.add_argument(
        "--fake-view",
        choices=["hide", "only", "review", "suspicious"],
        help="Как в ленте: скрыть / только possible / review / оба уровня",
    )
    export_rag = sub.add_parser(
        "export-rag",
        help="Нарезать полные тексты на чанки для локального RAG (JSONL или Parquet)",
    )
    export_rag.add_argument("--out", type=Path, required=True, help="Файл .jsonl или .parquet")
    export_rag.add_argument("--incremental", action="store_true", help="Дописать только новые статьи")
    export_rag.add_argument("--state", type=Path, default=None, help="Файл списка уже выгруженных id")
    export_rag.add_argument("--chunk-size", type=int, default=800)
    export_rag.add_argument("--chunk-overlap", type=int, default=120)
    export_rag.add_argument(
        "--embeddings",
        action="store_true",
        help="Добавить векторы rubert-tiny2 (нужен extra ml, только локально)",
    )
    export_rag.add_argument("--embed-model", default="cointegrated/rubert-tiny2")
    _add_search_filters(export_rag, limit_default=10**9)
    export_rag.add_argument(
        "--fake-view",
        choices=["hide", "only"],
        help="Как в ленте: скрыть или только «возможно фейк»",
    )
    ask = sub.add_parser("ask", help="Вопрос к выгруженным чанкам (локальный поиск; Ollama по флагу)")
    ask.add_argument("question", help="Текст вопроса")
    ask.add_argument("--chunks", type=Path, required=True, help="Файл из export-rag")
    ask.add_argument("--top-k", type=int, default=5)
    ask.add_argument("--ollama", action="store_true", help="Спросить локальную Ollama (по умолчанию выкл.)")
    ask.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    ask.add_argument("--ollama-model", default="qwen3:8b")
    ask.add_argument("--embed-model", default="cointegrated/rubert-tiny2")
    web = sub.add_parser("web", help="Локальный веб-интерфейс и JSON API")
    web.add_argument("--host", default=None, help="Адрес, по умолчанию 127.0.0.1")
    web.add_argument("--port", type=int, default=None, help="Порт, по умолчанию 8080")
    web.add_argument(
        "--no-browser",
        action="store_true",
        help="Не открывать браузер (только слушать порт)",
    )
    run.add_argument(
        "--no-browser",
        action="store_true",
        help="Зарезервировано: run не открывает браузер (флаг для единообразия скриптов)",
    )
    process = sub.add_parser("process", help="Разметить статьи без рубрики или тональности")
    process.add_argument("--limit", type=int, default=None, help="Сколько статей взять за запуск")
    process.add_argument("--all", action="store_true", help="Пересчитать даже уже размеченные статьи")
    process.add_argument(
        "--risk-threshold",
        type=float,
        default=None,
        help="Порог «возможно фейк» (по умолчанию pipeline.risk.threshold)",
    )
    process.add_argument(
        "--risk-threshold-review",
        type=float,
        default=None,
        help="Порог «требует проверки» (по умолчанию pipeline.risk.threshold_review)",
    )
    setup_ml = sub.add_parser(
        "setup-ml",
        help="Установить extra [ml] в текущий Python, скачать модели, проверить",
    )
    setup_ml.add_argument("--cpu", action="store_true", help="Torch CPU (по умолчанию без NVIDIA)")
    setup_ml.add_argument("--cuda", action="store_true", help="Torch с CUDA (индекс cu124)")
    setup_ml.add_argument("--yes", "-y", action="store_true", help="Без подтверждения")
    setup_ml.add_argument(
        "--no-process",
        action="store_true",
        help="Не запускать process после установки",
    )
    doctor = sub.add_parser(
        "doctor",
        help="Диагностика: Python, ML-пакеты, кэш HF/torch, модели, статьи без тональности",
    )
    doctor.add_argument(
        "--fix",
        action="store_true",
        help="Прописать pipeline.ml_cache: data/hf_cache в конфиг (без смены системных переменных)",
    )
    cluster = sub.add_parser(
        "cluster",
        help="Склеить похожие новости в события (векторная близость / TF-IDF)",
    )
    cluster.add_argument("--rebuild", action="store_true", help="Пересчитать event_id у всех статей")
    cluster.add_argument("--since", help="YYYY-MM-DD или ISO datetime — только статьи не раньше")
    cluster.add_argument("--threshold", type=float, default=None, help="Порог косинуса (выше — меньше склеек)")
    cluster.add_argument("--window-hours", type=int, default=None, help="Скользящее окно времени")
    cluster.add_argument("--no-embeddings", action="store_true", help="Только лексический запасной вариант")
    cluster.add_argument("--stats-only", action="store_true", help="Только метрики по текущим event_id")
    cluster.add_argument(
        "--eval",
        type=Path,
        default=None,
        help="Оценить precision/recall на jsonl пар (same: true/false)",
    )
    evaluate = sub.add_parser("eval", help="Посчитать accuracy и macro-F1 на ручной выборке")
    evaluate.add_argument("--set", type=Path, default=Path("eval/labels.jsonl"), help="Файл jsonl с полями category и sentiment")
    evaluate.add_argument("--risk", type=Path, default=None, help="jsonl с полем risk: possible, review или ok")
    evaluate.add_argument(
        "--cluster",
        type=Path,
        default=None,
        help="jsonl пар для склейки событий (поля a_title/a_text/b_title/b_text/same)",
    )
    evaluate.add_argument(
        "--risk-threshold",
        type=float,
        default=None,
        help="Порог possible для --risk",
    )
    evaluate.add_argument(
        "--risk-threshold-review",
        type=float,
        default=None,
        help="Порог review для --risk",
    )
    search = sub.add_parser("search", help="Поиск теми же фильтрами, что и API. Параметр можно повторять, --*-not исключает")
    _add_search_filters(search, limit_default=20)
    archive = sub.add_parser("archive", help="Старые месяцы в Parquet (zstd), на PostgreSQL можно удалить раздел")
    archive.add_argument("--before", required=True, help="YYYY-MM-DD, не включая эту дату")
    archive.add_argument("--out", type=Path, default=Path("data/archive"))
    archive.add_argument("--drop", action="store_true")
    migrate = sub.add_parser("migrate-sqlite", help="Перенести SQLite-базу в текущий database.url")
    migrate.add_argument("--sqlite", required=True, help="sqlite:///путь")
    bench = sub.add_parser("bench", help="Размер и задержка на синтетических статьях")
    bench.add_argument("--rows", type=int, default=1_000_000)
    bench.add_argument("--postgres", default="postgresql+psycopg://fast:fast@127.0.0.1:5432/fast_parser_bench")
    bench.add_argument("--out", type=Path, default=Path("data/bench"))
    return parser


def _add_search_filters(parser: argparse.ArgumentParser, *, limit_default: int) -> None:
    parser.add_argument("q", nargs="?", default=None, help="Запрос: фразы, OR, -исключить")
    parser.add_argument("--title", help="Слова только в заголовке")
    parser.add_argument("--body", help="Слова только в тексте")
    parser.add_argument("--period", choices=["today", "24h", "7d", "30d", "month", "365d"])
    parser.add_argument("--date-on", choices=["published", "collected"], default="published")
    parser.add_argument("--date-from")
    parser.add_argument("--date-to")
    parser.add_argument("--source", action="append")
    parser.add_argument("--source-not", action="append")
    parser.add_argument("--source-type", action="append")
    parser.add_argument("--source-type-not", action="append")
    parser.add_argument("--source-status", action="append")
    parser.add_argument("--official", choices=["yes", "no"])
    parser.add_argument("--region", action="append")
    parser.add_argument("--region-code", action="append")
    parser.add_argument("--region-code-not", action="append")
    parser.add_argument("--district", action="append")
    parser.add_argument("--district-not", action="append")
    parser.add_argument("--category", action="append")
    parser.add_argument("--category-not", action="append")
    parser.add_argument("--sentiment", action="append")
    parser.add_argument("--sentiment-not", action="append")
    parser.add_argument("--channel", action="append", choices=["rss", "telegram", "vk", "x"])
    parser.add_argument("--language", action="append")
    parser.add_argument("--status", action="append", help="pending или processed")
    parser.add_argument("--tag", action="append")
    parser.add_argument("--tag-not", action="append")
    parser.add_argument("--author", action="append")
    parser.add_argument("--domain", action="append")
    parser.add_argument("--url")
    parser.add_argument("--weekday", action="append", type=int, help="1=понедельник … 7=воскресенье")
    parser.add_argument("--hour", action="append", type=int)
    parser.add_argument("--sentiment-min", type=float)
    parser.add_argument("--sentiment-max", type=float)
    parser.add_argument("--category-confidence-min", type=float)
    parser.add_argument("--category-confidence-max", type=float)
    parser.add_argument("--fake-min", type=float)
    parser.add_argument("--fake-max", type=float)
    parser.add_argument("--fake-label", action="append")
    parser.add_argument("--fulltext", choices=["yes", "no"])
    parser.add_argument("--text-len-min", type=int)
    parser.add_argument("--text-len-max", type=int)
    parser.add_argument("--min-sources", type=int, help="Сколько источников должны повторить тот же текст")
    parser.add_argument("--fuzzy", action="store_true")
    parser.add_argument("--limit", type=int, default=limit_default)


def _ml_installed() -> bool:
    from fast_parser.pipeline.ml_models import ml_available

    return ml_available()


def _sources_command(settings: AppSettings, args) -> int:
    from fast_parser.source_manage import (
        add_source,
        auto_disable_dead,
        coverage_stats,
        discover_candidates,
        health_report,
        preview_source,
        remove_source,
        set_enabled,
    )

    cmd = args.sources_command
    if cmd == "add":
        detected = preview_source(args.url, settings)
        print(
            f"Тип: {detected.kind}\n"
            f"Имя: {detected.suggested_name}\n"
            f"id: {detected.suggested_id}\n"
            f"Сайт: {detected.site}"
        )
        if detected.feed_url:
            print(f"RSS: {detected.feed_url}")
        if detected.html_list_url:
            print(f"HTML-лента: {detected.html_list_url}")
        if detected.preview:
            print("Превью:")
            for item in detected.preview[:10]:
                print(f"  - {item.title[:80]} · {item.url}")
        if getattr(args, "preview_only", False):
            return 0
        session = open_session(settings)
        try:
            result = add_source(
                session,
                settings,
                url=args.url,
                name=args.name,
                source_type=args.source_type,
                role=args.role,
                region=args.region,
                region_code=args.region_code,
                federal_district=args.district,
                source_id=args.source_id,
                enable=not bool(args.disabled),
                detected=detected,
            )
        finally:
            session.close()
        print(f"Добавлен {result.source_id}")
        if result.warning:
            print(f"Внимание: {result.warning}", file=sys.stderr)
        return 0
    if cmd == "list":
        session = open_session(settings)
        try:
            stats = coverage_stats(session)
            from fast_parser.models import Source
            from sqlalchemy import select

            rows = list(session.scalars(select(Source).order_by(Source.id).limit(500)))
        finally:
            session.close()
        print(
            f"Источников (вкл.): {stats['sources_total']}, "
            f"субъектов со СМИ {stats['subjects_with_media']}/{stats['subjects']}, "
            f"на регион min/avg/max {stats['min_per_region']}/{stats['avg_per_region']}/{stats['max_per_region']}"
        )
        for row in rows[:50]:
            print(f"  {row.id}: {row.name} [{row.status}] {row.region_code or 'fed'}")
        if len(rows) > 50:
            print(f"  … ещё {len(rows) - 50}")
        return 0
    if cmd == "enable":
        session = open_session(settings)
        try:
            result = set_enabled(session, args.source_id, True)
        finally:
            session.close()
        print(f"Включён {result.source_id}")
        return 0
    if cmd == "disable":
        session = open_session(settings)
        try:
            result = set_enabled(session, args.source_id, False, reason=args.reason)
        finally:
            session.close()
        print(f"Выключен {result.source_id}")
        if result.warning:
            print(f"Внимание: {result.warning}", file=sys.stderr)
        return 0
    if cmd == "remove":
        session = open_session(settings)
        try:
            result = remove_source(
                session,
                args.source_id,
                delete_articles=bool(args.delete_articles),
            )
        finally:
            session.close()
        print(f"Удалён {result.source_id}")
        if result.warning:
            print(f"Внимание: {result.warning}", file=sys.stderr)
        return 0
    if cmd == "discover":
        found = discover_candidates(
            settings,
            region_code=getattr(args, "region_code", None),
            limit=int(args.limit),
        )
        print(f"Кандидатов: {len(found)}")
        for item in found:
            print(
                f"  [{item.kind}] {item.suggested_name} · {item.url} "
                f"({item.region_code or '—'}, превью {len(item.preview)})"
            )
        if args.add and found:
            session = open_session(settings)
            try:
                for item in found:
                    try:
                        result = add_source(
                            session,
                            settings,
                            url=item.url,
                            name=item.suggested_name,
                            region=item.region,
                            region_code=item.region_code,
                            federal_district=item.federal_district,
                            source_id=item.suggested_id,
                            enable=bool(args.enable),
                            detected=item,
                        )
                        print(f"  + {result.source_id}")
                    except ValueError as exc:
                        print(f"  skip: {exc}")
            finally:
                session.close()
        return 0
    if cmd == "health":
        session = open_session(settings)
        try:
            rows = health_report(session)
            dead = auto_disable_dead(session)
        finally:
            session.close()
        bad = [r for r in rows if not r["ok"]]
        print(f"Всего {len(rows)}, проблемных {len(bad)}, авто-выключено {len(dead)}")
        for row in bad[:40]:
            print(f"  ! {row['id']}: status={row['status']} feeds={row['feeds_enabled']}/{row['feeds']}")
        for sid in dead:
            print(f"  disabled: {sid}")
        return 0
    print(f"Неизвестная подкоманда sources: {cmd}", file=sys.stderr)
    return 2
