from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from datetime import date, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from fast_parser import __version__
from fast_parser.config import AppSettings, load_settings
from fast_parser.db import init_db
from fast_parser.service import open_session
from fast_parser.search_filters import facet_counts, parse_filters
from fast_parser.web.queries import (
    ArticleFilters,
    article_with_source,
    dashboard,
    region_coverage,
    risk_level_counts,
    search_articles,
    snippets,
    source_statuses,
    suspicious_articles,
)
from fast_parser.web.schemas import (
    ArticleDetail,
    ArticleListItem,
    ArticlePage,
    CollectResult,
    FeedStatus,
    RegionCoverage,
    RegionReport,
    SourceStatus,
    StatsReport,
)
from fast_parser.web_startup import (
    fail_startup,
    get_startup,
    mark_timing,
    reset_startup,
    set_ml_loading,
    set_stage,
)

_ROOT = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(_ROOT / "templates"))


def create_app(settings: AppSettings | None = None, *, eager: bool | None = None) -> FastAPI:
    """Build the web app.

    ``eager=True`` (tests / default under pytest): sync catalog immediately.
    ``eager=False`` (``fast-parser web``): listen first, bootstrap in lifespan so
    the splash / loading page never hits ERR_CONNECTION_REFUSED.
    """
    settings = settings or load_settings()
    if eager is None:
        eager = bool(os.environ.get("PYTEST_CURRENT_TEST"))

    if eager:
        reset_startup()
        set_stage("ready", "Готово")
        get_startup().ready = True
    else:
        reset_startup()
        set_stage("server", "Запуск сервера…")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Yield first so uvicorn binds the port before heavy catalog sync.
        # /loading and /api/startup stay reachable while bootstrap runs in background.
        bootstrap_task = None
        if not eager:
            import asyncio

            async def _bg() -> None:
                try:
                    await _bootstrap_app(app)
                except Exception as exc:
                    fail_startup(
                        str(exc),
                        hint="Проверьте порт и конфиг: <code>fast-parser doctor</code>",
                    )

            bootstrap_task = asyncio.create_task(_bg())
        yield
        if bootstrap_task is not None:
            import asyncio

            if not bootstrap_task.done():
                bootstrap_task.cancel()
                try:
                    await bootstrap_task
                except (asyncio.CancelledError, Exception):
                    pass

    app = FastAPI(
        title="fast_parser",
        version=__version__,
        description="Локальный сборщик российских государственных СМИ: лента, источники и сводка.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.factory = None
    app.mount("/static", StaticFiles(directory=str(_ROOT / "static")), name="static")

    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FAST_PARSER_DISABLE_SCHEDULER"):
        from fast_parser.collect_progress import reset_progress

        reset_progress()

    if eager:
        _bootstrap_sync(app, settings)

    @app.exception_handler(RequestValidationError)
    async def show_validation_error(request: Request, exc: RequestValidationError):
        lines = []
        for item in exc.errors():
            place = " ".join(str(part) for part in item.get("loc", []) if part != "query")
            lines.append(f"{place}: {item.get('msg')}" if place else str(item.get("msg")))
        text = "Фильтр не применился. " + " ".join(lines)
        accepts = request.headers.get("accept", "")
        if request.headers.get("HX-Request") or "text/html" in accepts:
            page = (
                "<!DOCTYPE html><html lang=\"ru\"><meta charset=\"utf-8\">"
                f"<title>Ошибка фильтра</title><p class=\"error\">{_escape(text)}</p>"
                "<p><a href=\"/\">Вернуться к ленте</a></p></html>"
            )
            return HTMLResponse(page, status_code=422)
        return JSONResponse(status_code=422, content={"detail": exc.errors()})

    def db_session():
        factory = app.state.factory
        if factory is None:
            raise HTTPException(status_code=503, detail="Сервер ещё запускается")
        session = factory()
        try:
            yield session
        finally:
            session.close()

    def _filters(
        source_id: list[str] = Query(default_factory=list, description="Источник, можно несколько"),
        source_id_not: list[str] = Query(default_factory=list, description="Исключить источники"),
        source_type: list[str] = Query(default_factory=list, description="Тип источника"),
        source_type_not: list[str] = Query(default_factory=list),
        source_status: list[str] = Query(default_factory=list, description="Состояние источника в каталоге"),
        source_status_not: list[str] = Query(default_factory=list),
        official: str | None = Query(default=None, description="yes — подтверждённый официальный источник"),
        region: list[str] = Query(default_factory=list, description="Название региона"),
        region_not: list[str] = Query(default_factory=list),
        region_code: list[str] = Query(default_factory=list, description="Код субъекта"),
        region_code_not: list[str] = Query(default_factory=list),
        federal_district: list[str] = Query(default_factory=list),
        federal_district_not: list[str] = Query(default_factory=list),
        category: list[str] = Query(default_factory=list, description="Рубрика, можно несколько"),
        category_not: list[str] = Query(default_factory=list, description="Исключить рубрики"),
        sentiment: list[str] = Query(default_factory=list),
        sentiment_not: list[str] = Query(default_factory=list),
        channel: list[str] = Query(default_factory=list, description="rss, telegram, vk или x"),
        channel_not: list[str] = Query(default_factory=list),
        language: list[str] = Query(default_factory=list),
        language_not: list[str] = Query(default_factory=list),
        pipeline_status: list[str] = Query(default_factory=list, description="pending или processed"),
        pipeline_status_not: list[str] = Query(default_factory=list),
        tag: list[str] = Query(default_factory=list, description="Метка из RSS"),
        tag_not: list[str] = Query(default_factory=list),
        author: list[str] = Query(default_factory=list),
        author_not: list[str] = Query(default_factory=list),
        domain: list[str] = Query(default_factory=list),
        domain_not: list[str] = Query(default_factory=list),
        fake_label: list[str] = Query(default_factory=list, description="Метка недостоверности, появится позже"),
        fake_label_not: list[str] = Query(default_factory=list),
        role: list[str] = Query(default_factory=list, description="media / authority / public"),
        role_not: list[str] = Query(default_factory=list),
        event_id: list[str] = Query(default_factory=list, description="ID события (кластер)"),
        weekday: list[int] = Query(default_factory=list, description="День недели публикации, 1=понедельник … 7=воскресенье, Москва"),
        hour: list[int] = Query(default_factory=list, description="Час публикации, 0–23, Москва"),
        url: str | None = None,
        date_on: str = Query(default="published", description="published или collected"),
        period: str | None = Query(default=None, description="today, 24h, 7d, 30d, month, 365d"),
        date_from: str | None = None,
        date_to: str | None = None,
        q: str | None = Query(default=None, description="Слова в заголовке и тексте: фраза, OR, -исключить"),
        title_q: str | None = Query(default=None, description="Слова только в заголовке"),
        body_q: str | None = Query(default=None, description="Слова только в тексте"),
        fuzzy: str | None = None,
        sentiment_min: str | None = None,
        sentiment_max: str | None = None,
        category_confidence_min: str | None = None,
        category_confidence_max: str | None = None,
        fake_score_min: str | None = None,
        fake_score_max: str | None = None,
        fake_view: str | None = Query(
            default=None,
            description="hide | only (possible) | review | suspicious (оба уровня)",
        ),
        sort: str | None = Query(default=None, description="published (по умолчанию) или risk"),
        has_fulltext: str | None = None,
        text_len_min: str | None = None,
        text_len_max: str | None = None,
        min_cluster_sources: str | None = Query(default=None, description="Текст встретился минимум у стольких источников"),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> ArticleFilters:
        return parse_filters(locals(), limit=limit, offset=offset)

    @app.get("/api/health")
    def health() -> dict:
        state = get_startup()
        return {
            "status": "ok" if state.ready else "starting",
            "version": __version__,
            "ready": state.ready,
        }

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon_ico():
        from fastapi.responses import FileResponse

        path = _ROOT / "static" / "favicon.svg"
        return FileResponse(path, media_type="image/svg+xml")

    @app.get("/api/startup")
    def api_startup() -> dict:
        return get_startup().to_public()

    @app.get("/loading", response_class=HTMLResponse)
    def loading_page(request: Request):
        state = get_startup()
        if state.ready:
            return RedirectResponse("/", status_code=303)
        return TEMPLATES.TemplateResponse(
            request,
            "loading.html",
            {"request": request, "progress": state.to_public(), "version": __version__},
        )

    @app.get("/api/facets")
    def api_facets(filters: ArticleFilters = Depends(_filters), session: Session = Depends(db_session)):
        """Счётчики значений при текущем фильтре. Свой фильтр фасета в подсчёт не входит."""
        return {"total": search_articles(session, filters)[1], "facets": facet_counts(session, filters)}

    @app.get("/api/articles", response_model=ArticlePage)
    def api_articles(filters: ArticleFilters = Depends(_filters), session: Session = Depends(db_session)):
        """Та же модель фильтра, что у страницы и у команды search. Параметр можно повторить, *_not исключает значение."""
        from fast_parser.cluster import event_source_counts

        rows, total = search_articles(session, filters)
        counts = event_source_counts(session, [a.event_id for a, _ in rows if a.event_id])
        return ArticlePage(
            total=total,
            limit=filters.limit,
            offset=filters.offset,
            items=[
                _list_item(
                    article,
                    source,
                    event_sources=counts.get(article.event_id or "", 0),
                )
                for article, source in rows
            ],
        )

    @app.get("/api/articles/{article_id}", response_model=ArticleDetail)
    def api_article(article_id: int, session: Session = Depends(db_session)):
        from fast_parser.cluster import event_source_counts

        found = article_with_source(session, article_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Статья не найдена")
        article, source = found
        sources_n = 0
        if article.event_id:
            sources_n = event_source_counts(session, [article.event_id]).get(article.event_id, 0)
        return _detail(article, source, event_sources=sources_n)

    @app.get("/api/sources", response_model=list[SourceStatus])
    def api_sources(session: Session = Depends(db_session)):
        return [_source_status(row) for row in source_statuses(session)]

    @app.get("/api/regions", response_model=RegionReport)
    def api_regions(session: Session = Depends(db_session)):
        items = [RegionCoverage.model_validate(row) for row in region_coverage(session)]
        return RegionReport(
            subjects_total=len(items),
            subjects_covered=sum(1 for item in items if item.covered),
            items=items,
        )

    @app.get("/api/stats", response_model=StatsReport)
    def api_stats(session: Session = Depends(db_session)):
        return StatsReport.model_validate(dashboard(session))

    @app.post("/api/collect", response_model=CollectResult)
    def api_collect(since: str | None = None):
        from fast_parser.collect_jobs import collect_status, start_collect_job

        progress = start_collect_job(settings, since=since)
        if progress.status == "running":
            return CollectResult(
                feeds_total=progress.sources_total,
                feeds_ok=0,
                feeds_not_modified=0,
                feeds_empty=0,
                feeds_error=progress.items_errors,
                items_fetched=0,
                items_new=progress.items_new,
                items_duplicate=progress.items_duplicate,
                items_updated=0,
                errors=[progress.message or "идёт сбор"] if progress.external else [],
            )
        # Rare: finished instantly
        return CollectResult(
            feeds_total=progress.sources_total,
            feeds_ok=0,
            feeds_not_modified=0,
            feeds_empty=0,
            feeds_error=progress.items_errors,
            items_fetched=0,
            items_new=progress.items_new,
            items_duplicate=progress.items_duplicate,
            items_updated=0,
            errors=[progress.error] if progress.error else [],
        )

    @app.get("/api/collect/status")
    def api_collect_status():
        from fast_parser.collect_jobs import collect_status

        return collect_status(settings).to_public()

    @app.middleware("http")
    async def startup_gate(request: Request, call_next):
        path = request.url.path
        allowed = path.startswith(
            ("/api/startup", "/api/health", "/static", "/loading", "/favicon.ico", "/docs", "/openapi", "/redoc")
        )
        if not allowed and not get_startup().ready:
            accept = request.headers.get("accept", "")
            if "text/html" in accept or path == "/":
                return TEMPLATES.TemplateResponse(
                    request,
                    "loading.html",
                    {"request": request, "progress": get_startup().to_public(), "version": __version__},
                )
            return JSONResponse(
                status_code=503,
                content={"detail": "Сервер ещё запускается", **get_startup().to_public()},
            )
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def feed_page(
        request: Request,
        filters: ArticleFilters = Depends(_filters),
        session: Session = Depends(db_session),
    ):
        if filters.limit not in (20, 50, 100, 200):
            filters.limit = 50
        page = _positive_int(request.query_params.get("page"))
        if page:
            filters.offset = (page - 1) * filters.limit
        rows, total = search_articles(session, filters)
        from fast_parser.cluster import event_source_counts

        event_ids = [a.event_id for a, _ in rows if a.event_id]
        context = {
            "request": request,
            "filters": filters,
            "facets": facet_counts(session, filters),
            "articles": rows,
            "event_sources": event_source_counts(session, event_ids),
            "snippets": snippets(session, rows, filters.text or filters.title_text or filters.body_text),
            "saved": _saved(session),
            "total": total,
            "pager": _pager(request, filters, total),
            "version": __version__,
        }
        from fast_parser.web.queries import fulltext_totals

        ready, total_articles = fulltext_totals(session)
        context["fulltext_ready"] = ready
        context["fulltext_total"] = total_articles
        from fast_parser.sentiment_hint import sentiment_hint_text, sentiment_uncomputed

        context["sentiment_missing"] = sentiment_uncomputed(session)
        context["sentiment_hint"] = sentiment_hint_text(session) if context["sentiment_missing"] else None
        from fast_parser.models import Article

        levels = risk_level_counts(session)
        context["fake_possible"] = levels["possible"]
        context["fake_review"] = levels["review"]
        context["problems"] = _query_problems(request)
        template = "browser.html" if request.headers.get("HX-Request") else "feed.html"
        return _page(request, template, context, session)

    @app.get("/suspicious", response_class=HTMLResponse)
    def suspicious_page(request: Request, session: Session = Depends(db_session)):
        rows = suspicious_articles(session, limit=100)
        levels = risk_level_counts(session)
        return _page(
            request,
            "suspicious.html",
            {
                "request": request,
                "articles": rows,
                "levels": levels,
                "version": __version__,
            },
            session,
        )

    @app.get("/api/suspicious")
    def api_suspicious(limit: int = Query(default=50, ge=1, le=200), session: Session = Depends(db_session)):
        rows = suspicious_articles(session, limit=limit)
        levels = risk_level_counts(session)
        items = []
        for article, source in rows:
            risk = ((article.extra or {}).get("risk") or {})
            items.append(
                {
                    "id": article.id,
                    "title": article.title,
                    "source": source.name,
                    "region": source.region,
                    "published_at": article.published_at.isoformat() if article.published_at else None,
                    "fake_score": article.fake_score,
                    "fake_label": article.fake_label,
                    "reasons": risk.get("reasons") or [],
                    "url": article.canonical_url,
                }
            )
        return {"levels": levels, "items": items}

    @app.get("/articles/{article_id}", response_class=HTMLResponse)
    def article_page(article_id: int, request: Request, session: Session = Depends(db_session)):
        found = article_with_source(session, article_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Статья не найдена")
        article = found[0]
        related_ids = ((article.extra or {}).get("risk") or {}).get("related_ids") or []
        related = []
        if related_ids:
            from fast_parser.models import Article

            related = list(session.scalars(select(Article).where(Article.id.in_(related_ids))))
        event_peers = []
        event_source_n = 0
        if article.event_id:
            from fast_parser.cluster import articles_for_event, event_source_counts

            peers = articles_for_event(session, article.event_id)
            event_peers = [(a, s) for a, s in peers if a.id != article.id][:12]
            event_source_n = event_source_counts(session, [article.event_id]).get(article.event_id, 0)
        ready, status_label = _fulltext_card_state(article, settings)
        return _page(
            request,
            "article.html",
            {
                "request": request,
                "article": article,
                "source": found[1],
                "related": related,
                "event_peers": event_peers,
                "event_sources": event_source_n,
                "fulltext_ready": ready,
                "fulltext_status_label": status_label,
                "message": request.query_params.get("saved"),
                "version": __version__,
            },
            session,
        )

    @app.post("/articles/{article_id}/fulltext")
    def article_fulltext_retry(article_id: int, session: Session = Depends(db_session)):
        found = article_with_source(session, article_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Статья не найдена")
        from fast_parser.rss.fulltext import run_fulltext

        report = run_fulltext(settings, article_ids=[article_id], retry_failed=True)
        if report.ok:
            msg = "Текст догружен"
        elif report.failed:
            msg = "Не удалось догрузить текст"
        else:
            msg = "В очереди / пропущено"
        return RedirectResponse(f"/articles/{article_id}?saved={msg}", status_code=303)

    @app.get("/events/{event_id}", response_class=HTMLResponse)
    def event_page(event_id: str, request: Request, session: Session = Depends(db_session)):
        from fast_parser.cluster import articles_for_event, event_source_counts

        rows = articles_for_event(session, event_id)
        if not rows:
            raise HTTPException(status_code=404, detail="Событие не найдено")
        sources_n = event_source_counts(session, [event_id]).get(event_id, 0)
        lead = rows[0][0]
        return _page(
            request,
            "event.html",
            {
                "request": request,
                "event_id": event_id,
                "title": lead.title or "Событие",
                "articles": rows,
                "source_count": sources_n,
                "version": __version__,
            },
            session,
        )

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, session: Session = Depends(db_session)):
        from fast_parser.source_manage import coverage_stats

        return _page(
            request,
            "sources.html",
            {
                "request": request,
                "rows": source_statuses(session),
                "coverage": coverage_stats(session),
                "preview": None,
                "message": request.query_params.get("saved"),
                "error": request.query_params.get("error"),
                "warning": request.query_params.get("warning"),
                "version": __version__,
            },
            session,
        )

    @app.post("/sources/preview", response_class=HTMLResponse)
    async def sources_preview(request: Request, session: Session = Depends(db_session)):
        from fast_parser.source_manage import coverage_stats, preview_source

        form = await request.form()
        url = str(form.get("url") or "").strip()
        try:
            preview = preview_source(url, settings)
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        return _page(
            request,
            "sources.html",
            {
                "request": request,
                "rows": source_statuses(session),
                "coverage": coverage_stats(session),
                "preview": preview,
                "message": None,
                "error": None,
                "warning": None,
                "version": __version__,
            },
            session,
        )

    @app.post("/sources/add")
    async def sources_add(request: Request, session: Session = Depends(db_session)):
        from fast_parser.source_manage import add_source, preview_source

        form = await request.form()
        url = str(form.get("url") or "").strip()
        try:
            detected = preview_source(url, settings)
            result = add_source(
                session,
                settings,
                url=url,
                name=str(form.get("name") or "").strip() or None,
                source_type=str(form.get("source_type") or "").strip() or None,
                role=str(form.get("role") or "").strip() or None,
                region=str(form.get("region") or "").strip() or None,
                region_code=str(form.get("region_code") or "").strip() or None,
                federal_district=str(form.get("federal_district") or "").strip() or None,
                source_id=str(form.get("source_id") or "").strip() or None,
                enable=str(form.get("enable") or "") in {"1", "true", "on", "yes"},
                detected=detected,
            )
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        q = f"saved=Добавлен+{result.source_id}"
        if result.warning:
            q += f"&warning={result.warning}"
        return RedirectResponse(f"/sources?{q}", status_code=303)

    @app.post("/sources/{source_id}/enable")
    def sources_enable(source_id: str, session: Session = Depends(db_session)):
        from fast_parser.source_manage import set_enabled

        try:
            set_enabled(session, source_id, True)
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        return RedirectResponse(f"/sources?saved=Включён+{source_id}", status_code=303)

    @app.post("/sources/{source_id}/disable")
    def sources_disable(source_id: str, session: Session = Depends(db_session)):
        from fast_parser.source_manage import set_enabled

        try:
            result = set_enabled(session, source_id, False)
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        q = f"saved=Выключен+{source_id}"
        if result.warning:
            q += f"&warning={result.warning}"
        return RedirectResponse(f"/sources?{q}", status_code=303)

    @app.post("/sources/{source_id}/edit")
    async def sources_edit(source_id: str, request: Request, session: Session = Depends(db_session)):
        from fast_parser.source_manage import edit_source

        form = await request.form()
        try:
            edit_source(
                session,
                source_id,
                name=str(form.get("name") or "").strip() or None,
                role=str(form.get("role") or "").strip() or None,
                region=str(form.get("region") or "").strip() or None,
                region_code=str(form.get("region_code") or "").strip() or None,
            )
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        return RedirectResponse(f"/sources?saved=Изменён+{source_id}", status_code=303)

    @app.post("/sources/{source_id}/remove")
    async def sources_remove(source_id: str, request: Request, session: Session = Depends(db_session)):
        from fast_parser.source_manage import remove_source

        form = await request.form()
        try:
            result = remove_source(
                session,
                source_id,
                delete_articles=str(form.get("delete_articles") or "") in {"1", "true", "on"},
            )
        except Exception as exc:
            return RedirectResponse(f"/sources?error={exc}", status_code=303)
        q = f"saved=Удалён+{source_id}"
        if result.warning:
            q += f"&warning={result.warning}"
        return RedirectResponse(f"/sources?{q}", status_code=303)

    @app.get("/regions", response_class=HTMLResponse)
    def regions_page(request: Request, session: Session = Depends(db_session)):
        items = region_coverage(session)
        return _page(
            request,
            "regions.html",
            {
                "request": request,
                "items": items,
                "covered": sum(1 for item in items if item["covered"]),
                "total": len(items),
                "version": __version__,
            },
            session,
        )

    @app.get("/stats", response_class=HTMLResponse)
    def stats_page(request: Request, session: Session = Depends(db_session)):
        return _page(
            request,
            "stats.html",
            {"request": request, "stats": dashboard(session), "version": __version__},
            session,
        )

    @app.get("/trends", response_class=HTMLResponse)
    def trends_page(
        request: Request,
        filters: ArticleFilters = Depends(_filters),
        session: Session = Depends(db_session),
    ):
        import json
        from urllib.parse import urlencode

        from fast_parser.trends import build_trends
        from fast_parser.web.queries import filter_choices

        filters = _trends_filters(filters, request)
        report = build_trends(session, filters)
        query_pairs = [
            (key, value)
            for key, value in request.query_params.multi_items()
            if key not in {"limit", "offset", "page"}
        ]
        return _page(
            request,
            "trends.html",
            {
                "request": request,
                "filters": filters,
                "choices": filter_choices(session),
                "report": report,
                "report_json": json.dumps(report.as_dict(), ensure_ascii=False),
                "query_string": urlencode(query_pairs),
                "version": __version__,
            },
            session,
        )

    @app.get("/api/trends")
    def api_trends(
        request: Request,
        filters: ArticleFilters = Depends(_filters),
        session: Session = Depends(db_session),
    ):
        from fast_parser.trends import build_trends

        filters = _trends_filters(filters, request)
        return build_trends(session, filters).as_dict()

    @app.get("/trends.csv")
    def trends_csv(
        request: Request,
        filters: ArticleFilters = Depends(_filters),
        session: Session = Depends(db_session),
    ):
        from fastapi.responses import Response

        from fast_parser.trends import build_trends, export_trends_csv

        filters = _trends_filters(filters, request)
        report = build_trends(session, filters)
        return Response(
            content=export_trends_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="trends.csv"'},
        )

    @app.get("/trends.xlsx")
    def trends_xlsx(
        request: Request,
        filters: ArticleFilters = Depends(_filters),
        session: Session = Depends(db_session),
    ):
        import tempfile
        from pathlib import Path

        from fastapi.responses import FileResponse

        from fast_parser.trends import build_trends, export_trends_xlsx

        filters = _trends_filters(filters, request)
        report = build_trends(session, filters)
        tmp = Path(tempfile.gettempdir()) / "fast-parser-trends.xlsx"
        export_trends_xlsx(report, tmp)
        return FileResponse(
            tmp,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="trends.xlsx",
        )

    @app.get("/digest", response_class=HTMLResponse)
    def digest_page(
        request: Request,
        session: Session = Depends(db_session),
        date: str | None = None,
        region: str | None = None,
        category: str | None = None,
        query: str | None = None,
    ):
        from datetime import date as date_type

        from fast_parser.digest import build_digest, default_digest_day
        from fast_parser.models import Article, Source

        day = date_type.fromisoformat(date) if date else default_digest_day()
        report = build_digest(
            session,
            day=day,
            region=region or None,
            category=category or None,
            query=query or None,
        )
        region_names = sorted(
            {
                name
                for name in session.scalars(select(Source.region).where(Source.region.is_not(None))).all()
                if name
            }
        )
        category_names = sorted(
            {
                name
                for name in session.scalars(select(Article.category).where(Article.category.is_not(None))).all()
                if name
            }
        )
        return _page(
            request,
            "digest.html",
            {
                "request": request,
                "report": report,
                "day": day.isoformat(),
                "region": region or "",
                "category": category or "",
                "query": query or "",
                "region_names": region_names,
                "category_names": category_names,
                "version": __version__,
            },
            session,
        )

    @app.get("/digest/download")
    def digest_download(
        session: Session = Depends(db_session),
        date: str | None = None,
        region: str | None = None,
        category: str | None = None,
        query: str | None = None,
        format: str = "md",
    ):
        from datetime import date as date_type

        from fastapi.responses import Response

        from fast_parser.digest import build_digest, default_digest_day, digest_filename, render_html, render_markdown

        day = date_type.fromisoformat(date) if date else default_digest_day()
        report = build_digest(
            session,
            day=day,
            region=region or None,
            category=category or None,
            query=query or None,
        )
        fmt = format if format in {"md", "html"} else "md"
        body = render_html(report) if fmt == "html" else render_markdown(report)
        media = "text/html; charset=utf-8" if fmt == "html" else "text/markdown; charset=utf-8"
        filename = digest_filename(report, fmt=fmt)
        return Response(
            body,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/searches")
    async def save_search(request: Request, session: Session = Depends(db_session)):
        from fast_parser.models import SavedSearch
        from fast_parser.timeutil import utcnow

        form = await request.form()
        name = str(form.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Нужно имя поиска")
        filters = parse_filters(form)
        payload = filters.to_query()
        existing = session.scalar(select(SavedSearch).where(SavedSearch.name == name))
        if existing is None:
            session.add(SavedSearch(name=name, query_json=payload, created_at=utcnow()))
        else:
            existing.query_json = payload
        session.commit()
        return RedirectResponse("/", status_code=303)

    @app.get("/export.csv")
    def export_csv(filters: ArticleFilters = Depends(_filters), session: Session = Depends(db_session)):
        from fastapi.responses import Response

        filters.limit = 5000
        filters.offset = 0
        rows, _total = search_articles(session, filters)
        body = _csv(rows)
        return Response(body, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=articles.csv"})

    @app.get("/export", response_class=HTMLResponse)
    def export_page(request: Request, session: Session = Depends(db_session)):
        from fast_parser.export_jobs import SYNC_ROW_THRESHOLD, get_job, list_recent_exports
        from fast_parser.export_xlsx import count_filtered_articles, count_matching_articles, estimate_export
        from fast_parser.web.queries import filter_choices

        filters, fmt, include_text, limit_error = _export_form_state(request)
        matched = count_matching_articles(session, filters)
        rows = count_filtered_articles(session, filters)
        preview = estimate_export(rows, include_text=include_text)
        preview["matched"] = matched
        preview["limit"] = filters.limit if filters.limit and filters.limit < 10**9 else None
        job = get_job(request.query_params.get("job") or "")
        return _page(
            request,
            "export.html",
            {
                "request": request,
                "filters": filters,
                "choices": filter_choices(session),
                "preview": preview,
                "sync_threshold": SYNC_ROW_THRESHOLD,
                "format": fmt,
                "include_text": include_text,
                "limit_error": limit_error,
                "limit_value": _export_limit_display(filters, request.query_params),
                "recent": list_recent_exports(settings),
                "job": job.to_public() if job else None,
                "version": __version__,
            },
            session,
        )

    @app.get("/export/preview", response_class=HTMLResponse)
    def export_preview(request: Request, session: Session = Depends(db_session)):
        from fast_parser.export_jobs import SYNC_ROW_THRESHOLD
        from fast_parser.export_xlsx import count_filtered_articles, count_matching_articles, estimate_export

        filters, _fmt, include_text, limit_error = _export_form_state(request)
        matched = count_matching_articles(session, filters)
        rows = count_filtered_articles(session, filters)
        preview = estimate_export(rows, include_text=include_text)
        preview["matched"] = matched
        preview["limit"] = filters.limit if filters.limit and filters.limit < 10**9 else None
        return TEMPLATES.TemplateResponse(
            request,
            "export_preview.html",
            {
                "request": request,
                "preview": preview,
                "sync_threshold": SYNC_ROW_THRESHOLD,
                "limit_error": limit_error,
            },
        )

    @app.post("/export/run")
    async def export_run(request: Request, session: Session = Depends(db_session)):
        from fastapi.responses import FileResponse

        from fast_parser.export_jobs import (
            SYNC_ROW_THRESHOLD,
            run_export_sync,
            start_export_job,
        )
        from fast_parser.export_xlsx import count_filtered_articles, count_matching_articles, estimate_export
        from fast_parser.web.queries import filter_choices

        form = await request.form()
        filters, fmt, include_text, limit_error = _export_form_state(form)
        if limit_error:
            from fast_parser.export_jobs import list_recent_exports

            matched = count_matching_articles(session, filters)
            rows = count_filtered_articles(session, filters)
            preview = estimate_export(rows, include_text=include_text)
            preview["matched"] = matched
            preview["limit"] = None
            return _page(
                request,
                "export.html",
                {
                    "request": request,
                    "filters": filters,
                    "choices": filter_choices(session),
                    "preview": preview,
                    "sync_threshold": SYNC_ROW_THRESHOLD,
                    "format": fmt,
                    "include_text": include_text,
                    "limit_error": limit_error,
                    "limit_value": str(_raw_get(form, "limit") or ""),
                    "recent": list_recent_exports(settings),
                    "job": None,
                    "version": __version__,
                },
                session,
                status_code=422,
            )
        rows = count_filtered_articles(session, filters)
        if rows > SYNC_ROW_THRESHOLD:
            job = start_export_job(
                settings,
                filters=filters,
                fmt=fmt,
                include_text=include_text,
                also_csv=False,
            )
            return RedirectResponse(f"/export?job={job.id}", status_code=303)
        path, _written = run_export_sync(
            settings,
            filters=filters,
            fmt=fmt,
            include_text=include_text,
        )
        media = (
            "text/csv; charset=utf-8"
            if fmt == "csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(path, media_type=media, filename=path.name)

    @app.get("/export/jobs/{job_id}", response_class=HTMLResponse)
    def export_job_status(job_id: str, request: Request):
        from fastapi import HTTPException

        from fast_parser.export_jobs import get_job

        job = get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return TEMPLATES.TemplateResponse(
            request,
            "export_job.html",
            {"request": request, "job": job.to_public()},
        )

    @app.get("/export/files/{filename}")
    def export_file_download(filename: str):
        from fastapi import HTTPException
        from fastapi.responses import FileResponse

        from fast_parser.export_jobs import exports_dir

        safe = Path(filename).name
        path = exports_dir(settings) / safe
        if not path.exists() or not path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден")
        media = (
            "text/csv; charset=utf-8"
            if path.suffix.lower() == ".csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(path, media_type=media, filename=safe)

    @app.get("/export.xlsx")
    def export_xlsx_route(request: Request, session: Session = Depends(db_session)):
        """Compatibility: redirect to the export form with the same query."""
        query = request.url.query
        target = "/export"
        if query:
            target = f"/export?{query}"
        return RedirectResponse(target, status_code=303)

    @app.get("/export.parquet")
    def export_parquet(filters: ArticleFilters = Depends(_filters), session: Session = Depends(db_session)):
        from fastapi.responses import Response

        filters.limit = 5000
        filters.offset = 0
        rows, _total = search_articles(session, filters)
        payload = _parquet(rows)
        return Response(
            payload,
            media_type="application/vnd.apache.parquet",
            headers={"Content-Disposition": "attachment; filename=articles.parquet"},
        )

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, session: Session = Depends(db_session)):
        from fast_parser.ml_setup import doctor
        from fast_parser.schedule_util import apply_schedule_defaults

        state = apply_schedule_defaults(session, settings)
        report = doctor(settings)
        return _page(
            request,
            "settings.html",
            {
                "request": request,
                "state": state,
                "message": request.query_params.get("saved"),
                "error": request.query_params.get("error"),
                "ml": report,
                "version": __version__,
            },
            session,
        )

    @app.post("/settings/ml")
    async def settings_ml_install(request: Request):
        from fast_parser.ml_setup import start_ml_job

        form = await request.form()
        mode = str(form.get("mode") or "cpu").strip().lower()
        if mode not in {"cpu", "cuda"}:
            mode = "cpu"
        job = start_ml_job(settings, mode=mode)
        if request.headers.get("HX-Request"):
            return _ml_job_fragment(request, job)
        return RedirectResponse(f"/settings/ml/jobs/{job.id}", status_code=303)

    @app.post("/settings/ml-cache")
    def settings_ml_cache_fix():
        from fast_parser.ml_cache import fix_project_cache

        report = fix_project_cache(settings)
        msg = report.hint or "Кэш исправлен"
        return RedirectResponse(f"/settings?saved={msg}", status_code=303)

    @app.get("/settings/ml/jobs/{job_id}", response_class=HTMLResponse)
    def settings_ml_job(job_id: str, request: Request, session: Session = Depends(db_session)):
        from fast_parser.ml_setup import doctor, get_ml_job
        from fast_parser.schedule_util import apply_schedule_defaults

        job = get_ml_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        if request.headers.get("HX-Request"):
            return _ml_job_fragment(request, job)
        state = apply_schedule_defaults(session, settings)
        return _page(
            request,
            "settings.html",
            {
                "request": request,
                "state": state,
                "ml_job": job,
                "ml": doctor(settings),
                "message": None,
                "error": None,
                "version": __version__,
            },
            session,
        )

    @app.get("/api/ml/status")
    def api_ml_status():
        from fast_parser.ml_setup import doctor

        return doctor(settings).to_public()

    @app.post("/api/ml/install")
    def api_ml_install(mode: str = Query(default="cpu")):
        from fast_parser.ml_setup import start_ml_job

        chosen = mode if mode in {"cpu", "cuda"} else "cpu"
        job = start_ml_job(settings, mode=chosen)
        return job.to_public()

    @app.get("/api/ml/jobs/{job_id}")
    def api_ml_job(job_id: str):
        from fast_parser.ml_setup import get_ml_job

        job = get_ml_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return job.to_public()

    @app.post("/settings")
    async def settings_save(request: Request, session: Session = Depends(db_session)):
        from fast_parser.schedule_util import apply_schedule_defaults, parse_every, parse_since

        form = await request.form()
        state = apply_schedule_defaults(session, settings)
        try:
            every = str(form.get("every") or state.every or "2h")
            label, seconds = parse_every(every)
            state.every = label
            state.every_seconds = seconds
            since_raw = str(form.get("since_date") or "").strip()
            state.since_date = parse_since(since_raw).isoformat() if since_raw else None
            state.enabled = str(form.get("enabled") or "") in {"1", "true", "on", "yes"}
            state.export_rag = str(form.get("export_rag") or "") in {"1", "true", "on", "yes"}
            path = str(form.get("export_rag_path") or "").strip()
            if path:
                state.export_rag_path = path
            state.digest_enabled = str(form.get("digest_enabled") or "") in {"1", "true", "on", "yes"}
            digest_at = str(form.get("digest_at") or "").strip() or "07:00"
            state.digest_at = digest_at
            digest_format = str(form.get("digest_format") or "md").strip().lower()
            state.digest_format = digest_format if digest_format in {"md", "html"} else "md"
            digest_dir = str(form.get("digest_dir") or "").strip()
            if digest_dir:
                state.digest_dir = digest_dir
            state.digest_regions = str(form.get("digest_regions") or "").strip() or None
            state.digest_categories = str(form.get("digest_categories") or "").strip() or None
            session.commit()
            return RedirectResponse("/settings?saved=Сохранено", status_code=303)
        except ValueError as exc:
            return RedirectResponse(f"/settings?error={exc}", status_code=303)

    @app.post("/collect")
    async def collect_page(request: Request, session: Session = Depends(db_session)):
        from fast_parser.collect_jobs import start_collect_job

        since = None
        if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded") or (
            request.headers.get("content-type", "").startswith("multipart/")
        ):
            form = await request.form()
            since = str(form.get("since") or "").strip() or None
        if since is None:
            from fast_parser.schedule_util import get_schedule_state

            state = get_schedule_state(session)
            since = state.since_date
        try:
            start_collect_job(settings, since=since)
        except ValueError as exc:
            if request.headers.get("HX-Request"):
                return HTMLResponse(f"<p class='error'>{exc}</p>")
            return RedirectResponse(f"/settings?error={exc}", status_code=303)
        if request.headers.get("HX-Request"):
            return _collect_progress_fragment(request, session)
        return RedirectResponse("/?collecting=1", status_code=303)

    @app.get("/collect/progress", response_class=HTMLResponse)
    def collect_progress_fragment(request: Request, session: Session = Depends(db_session)):
        return _collect_progress_fragment(request, session)

    return app


async def _bootstrap_app(app: FastAPI) -> None:
    import asyncio

    await asyncio.to_thread(_bootstrap_sync, app, app.state.settings)


def _bootstrap_sync(app: FastAPI, settings: AppSettings) -> None:
    """DB, catalog, light ML cache check, scheduler. Heavy torch load stays lazy."""
    t0 = time.perf_counter()
    set_stage("database", "БД и миграции…")
    factory = init_db(settings.database.url)
    mark_timing("database", (time.perf_counter() - t0) * 1000)

    t1 = time.perf_counter()
    set_stage("catalog", "Каталог источников…")
    synced = open_session(settings)
    synced.close()
    app.state.factory = factory
    mark_timing("catalog", (time.perf_counter() - t1) * 1000)

    t2 = time.perf_counter()
    set_stage("ml", "Проверка ML-кэша…")
    set_ml_loading(True)
    try:
        from fast_parser.ml_cache import ensure_ml_cache

        ensure_ml_cache(settings)
    except Exception:
        pass
    # Do not import torch / warm models here — first process/request loads them.
    set_ml_loading(False, ready=True)
    mark_timing("ml", (time.perf_counter() - t2) * 1000)

    t3 = time.perf_counter()
    set_stage("scheduler", "Планировщик…")
    _start_web_scheduler(settings)
    mark_timing("scheduler", (time.perf_counter() - t3) * 1000)

    set_stage("ready", "Готово")
    get_startup().ready = True
    mark_timing("total", (time.perf_counter() - t0) * 1000)


_scheduler_started = False


def _start_web_scheduler(settings: AppSettings) -> None:
    """Background loop while `fast-parser web` is up and schedule.enabled."""
    import os

    global _scheduler_started
    if _scheduler_started:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FAST_PARSER_DISABLE_SCHEDULER"):
        return
    _scheduler_started = True

    def worker() -> None:
        import time

        from fast_parser.collect_run import collect
        from fast_parser.schedule_util import apply_schedule_defaults

        while True:
            try:
                session = open_session(settings)
                try:
                    state = apply_schedule_defaults(session, settings)
                    enabled = bool(state.enabled)
                    seconds = max(int(state.every_seconds or 7200), 1)
                    since = state.since_date
                finally:
                    session.close()
                if enabled:
                    try:
                        from fast_parser.collect_progress import (
                            begin_progress,
                            finish_progress,
                            is_running,
                            update_progress,
                        )

                        if not is_running():
                            begin_progress(message="Расписание: сбор…")
                        report = collect(
                            settings,
                            since=since,
                            interactive=False,
                            use_lock=True,
                            track_progress=True,
                        )
                        update_progress(
                            items_new=report.stats.items_new,
                            items_errors=report.stats.feeds_error,
                            sources_total=report.stats.feeds_total,
                            sources_done=report.stats.feeds_total,
                        )
                        finish_progress(
                            ok=True,
                            message=f"Готово: новых {report.stats.items_new}, ошибок {report.stats.feeds_error}",
                        )
                    except RuntimeError as exc:
                        # Overlap with manual/CLI collect — UI already shows running.
                        log = __import__("logging").getLogger(__name__)
                        log.info("расписание: %s", exc)
                    except Exception as exc:
                        try:
                            from fast_parser.collect_progress import finish_progress, is_running

                            if is_running():
                                finish_progress(ok=False, error=str(exc))
                        except Exception:
                            pass
                try:
                    from fast_parser.digest import maybe_run_scheduled_digests

                    maybe_run_scheduled_digests(settings)
                except Exception:
                    pass
                time.sleep(seconds if enabled else 15)
            except Exception:
                time.sleep(30)

    import threading

    thread = threading.Thread(target=worker, name="fast-parser-schedule", daemon=True)
    thread.start()


_NUMBER_FIELDS = (
    "sentiment_min",
    "sentiment_max",
    "category_confidence_min",
    "category_confidence_max",
    "fake_score_min",
    "fake_score_max",
)
_INTEGER_FIELDS = ("text_len_min", "text_len_max", "min_cluster_sources")


def _query_problems(request: Request) -> list[str]:
    problems = []
    for key in _NUMBER_FIELDS + _INTEGER_FIELDS:
        raw = request.query_params.get(key)
        if raw is None or not str(raw).strip():
            continue
        try:
            int(raw) if key in _INTEGER_FIELDS else float(raw)
        except ValueError:
            problems.append(f"«{key}» должно быть числом, сейчас там «{raw}».")
    for key in ("date_from", "date_to"):
        raw = request.query_params.get(key)
        if raw is None or not str(raw).strip():
            continue
        try:
            date.fromisoformat(str(raw)[:10])
        except ValueError:
            problems.append(f"«{key}» должно быть датой ГГГГ-ММ-ДД, сейчас там «{raw}».")
    return problems


def _escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _positive_int(value: str | None) -> int | None:
    if value is None or not str(value).strip().isdigit():
        return None
    number = int(value)
    return number if number > 0 else None


def _pager(request: Request, filters: ArticleFilters, total: int) -> dict:
    limit = filters.limit
    pages = max(1, (total + limit - 1) // limit) if total else 1
    page = min(filters.offset // limit + 1, pages)

    def href(number: int, size: int = limit) -> str:
        pairs = [
            (key, value)
            for key, value in request.query_params.multi_items()
            if key not in {"page", "offset", "limit"}
        ]
        pairs.append(("limit", str(size)))
        if number > 1:
            pairs.append(("page", str(number)))
        from urllib.parse import urlencode

        return "/?" + urlencode(pairs)

    nearby: list[int | None] = []
    wanted = sorted({n for n in (1, pages, page - 2, page - 1, page, page + 1, page + 2) if 1 <= n <= pages})
    previous = 0
    for number in wanted:
        if previous and number > previous + 1:
            nearby.append(None)
        nearby.append(number)
        previous = number
    return {
        "page": page,
        "pages": pages,
        "limit": limit,
        "sizes": (20, 50, 100, 200),
        "href": href,
        "nearby": nearby,
    }


def _ml_job_fragment(request: Request, job) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request,
        "ml_job.html",
        {"request": request, "job": job, "version": __version__},
    )


def _fulltext_card_state(article, settings: AppSettings) -> tuple[bool, str | None]:
    min_chars = settings.collector.fulltext_min_chars
    text = article.text or ""
    if article.fulltext_status == "ok" and len(text) >= min_chars:
        return True, None
    if article.content_origin in {"extracted", "telegram", "vk"} and len(text) >= min_chars:
        return True, None
    if article.fulltext_status == "failed":
        reason = article.fulltext_error or "неизвестная причина"
        return False, f"не удалось: {reason}"
    if article.fulltext_next_at is not None:
        moment = article.fulltext_next_at
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        local = moment.astimezone(ZoneInfo("Europe/Moscow")).strftime("%H:%M")
        return False, f"ожидает повтора в {local} МСК"
    if article.fulltext_status == "pending":
        return False, "ожидает догрузки полного текста"
    if len(text) < min_chars:
        return False, "только анонс (rss) — полного текста нет офлайн"
    return True, None


def _collect_progress_fragment(request: Request, session: Session):
    from fast_parser.collect_jobs import collect_status

    progress = collect_status(request.app.state.settings)
    public = progress.to_public()
    return TEMPLATES.TemplateResponse(
        request,
        "collect_progress.html",
        {
            "request": request,
            "progress": progress,
            "progress_pct": public["progress_pct"],
            "version": __version__,
            "last_collect": _last_collect(session),
            "collect_busy": progress.status == "running",
            "oob_button": True,
        },
    )


def _page(request: Request, template: str, context: dict, session: Session, *, status_code: int = 200):
    context = dict(context)
    context.setdefault("version", __version__)
    context["last_collect"] = _last_collect(session)
    from fast_parser.collect_jobs import collect_status
    from fast_parser.ml_setup import ml_packages_installed

    progress = collect_status(request.app.state.settings)
    context.setdefault("progress", progress)
    context.setdefault("progress_pct", progress.to_public()["progress_pct"])
    context.setdefault("collect_busy", progress.status == "running")
    context.setdefault("oob_button", False)
    show_banner = not ml_packages_installed()
    dismiss = request.cookies.get("ml_banner_dismiss") == "1"
    context.setdefault("ml_banner", show_banner and not dismiss)
    startup = get_startup()
    context.setdefault("ml_loading", bool(startup.ml_loading))
    return TEMPLATES.TemplateResponse(request, template, context, status_code=status_code)


def _last_collect(session: Session) -> str | None:
    from sqlalchemy import func

    from fast_parser.models import FeedState, TelegramCursor

    moments = [
        session.scalar(select(func.max(FeedState.last_success_at))),
        session.scalar(select(func.max(TelegramCursor.updated_at))),
    ]
    latest = max((item for item in moments if item is not None), default=None)
    if latest is None:
        return None
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    return latest.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")


def _saved(session: Session) -> list:
    from fast_parser.models import SavedSearch

    return list(session.scalars(select(SavedSearch).order_by(SavedSearch.name)))


def _unlink_later(path: Path):
    from starlette.background import BackgroundTask

    def _remove() -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    return BackgroundTask(_remove)


def _trends_filters(filters: ArticleFilters, request: Request) -> ArticleFilters:
    """Default trends window is 30 days when the form is empty."""
    from dataclasses import replace

    from fast_parser.search_filters import resolve_period

    has_period = bool(request.query_params.get("period"))
    has_dates = bool(request.query_params.get("date_from") or request.query_params.get("date_to"))
    if not has_period and not has_dates:
        filters = replace(filters, period="30d")
    filters.limit = 10**9
    filters.offset = 0
    return resolve_period(filters)


def _export_form_state(raw) -> tuple[ArticleFilters, str, bool, str | None]:
    """Parse export form/query into filters, format, include_text and limit error."""
    from fastapi import Request

    from fast_parser.search_filters import parse_filters

    if isinstance(raw, Request):
        payload = raw.query_params
    else:
        payload = raw
    # Starlette FormData / QueryParams both support getlist.
    fmt = "csv" if str(_raw_get(payload, "format") or "xlsx").lower() == "csv" else "xlsx"
    include_raw = _raw_get(payload, "include_text")
    include_text = True if include_raw is None else str(include_raw).lower() in {"1", "true", "yes", "on", "да"}
    # Empty limit means all. Non-integer / <=0 → clear form error.
    limit_raw = _raw_get(payload, "limit")
    limit_error: str | None = None
    if limit_raw is None or str(limit_raw).strip() == "":
        limit = 10**9
    else:
        text = str(limit_raw).strip().replace(" ", "")
        try:
            parsed = int(text)
        except ValueError:
            parsed = None
        if parsed is None:
            limit_error = "Количество новостей должно быть целым числом (например 5000 или 2878)."
            limit = 10**9
        elif parsed <= 0:
            limit_error = "Количество новостей должно быть больше нуля."
            limit = 10**9
        else:
            limit = parsed
    filters = parse_filters(payload, limit=limit, offset=0)
    sort = (_raw_get(payload, "sort") or filters.sort or "date").lower()
    filters.sort = "risk" if sort == "risk" else "date"
    if filters.period == "all":
        filters.date_from = None
        filters.date_to = None
        filters.time_from = None
        filters.time_to = None
    return filters, fmt, include_text, limit_error


def _export_limit_display(filters: ArticleFilters, raw) -> str:
    """Value shown in the limit input (empty when unlimited)."""
    raw_limit = _raw_get(raw, "limit")
    if raw_limit is not None and str(raw_limit).strip() != "":
        return str(raw_limit).strip()
    if filters.limit and filters.limit < 10**9:
        return str(filters.limit)
    return ""


def _raw_get(raw, key: str):
    if hasattr(raw, "getlist"):
        values = [item for item in raw.getlist(key) if str(item).strip() != ""]
        return values[-1] if values else None
    if hasattr(raw, "get"):
        return raw.get(key)
    if isinstance(raw, dict):
        return raw.get(key)
    return None


def _csv(rows) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", "source", "title", "published_at", "category", "sentiment", "url"])
    for article, source in rows:
        writer.writerow(
            [
                article.id,
                source.id,
                article.title,
                article.published_at.isoformat() if article.published_at else "",
                article.category or "",
                article.sentiment or "",
                article.canonical_url,
            ]
        )
    return buffer.getvalue()


def _parquet(rows) -> bytes:
    import duckdb

    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE export_batch (id BIGINT, source_id VARCHAR, title VARCHAR, url VARCHAR, category VARCHAR, sentiment VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO export_batch VALUES (?,?,?,?,?,?)",
        [(article.id, source.id, article.title, article.canonical_url, article.category, article.sentiment) for article, source in rows],
    )
    path = "/tmp/fast-parser-export.parquet"
    connection.execute(f"COPY export_batch TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    connection.close()
    return Path(path).read_bytes()


def _list_item(article, source, *, event_sources: int = 0) -> ArticleListItem:
    return ArticleListItem(
        id=article.id,
        source_id=source.id,
        source_name=source.name,
        source_type=source.type,
        region=source.region,
        region_code=source.region_code,
        federal_district=source.federal_district,
        title=article.title,
        summary=article.summary,
        url=article.canonical_url,
        published_at=article.published_at,
        category=article.category,
        sentiment=article.sentiment,
        fake_score=article.fake_score,
        event_id=article.event_id,
        event_sources=event_sources,
    )


def _detail(article, source, *, event_sources: int = 0) -> ArticleDetail:
    base = _list_item(article, source, event_sources=event_sources)
    return ArticleDetail(
        **base.model_dump(),
        text=article.text or "",
        authors=list(article.authors or []),
        sentiment_score=article.sentiment_score,
        content_origin=article.content_origin,
        fake_label=article.fake_label,
    )


def _source_status(row: dict) -> SourceStatus:
    source = row["source"]
    return SourceStatus(
        id=source.id,
        name=source.name,
        type=source.type,
        site=source.site,
        status=source.status,
        region=source.region,
        region_code=source.region_code,
        federal_district=source.federal_district,
        telegram_username=source.telegram_username,
        feeds=[FeedStatus.model_validate(feed) for feed in row["feeds"]],
    )
