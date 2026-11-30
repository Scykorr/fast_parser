import asyncio

import httpx

from fast_parser.models import Article
from fast_parser.rss.fulltext import drain_fulltext
from fast_parser.service import collect_enabled, open_session
from fast_parser.timeutil import utcnow

from conftest import settings_for

CATALOG = """
sources:
  - id: alpha
    name: Альфа
    type: test
    site: https://alpha.example
    status: ok
    rss:
      - url: https://alpha.example/rss.xml
        check: ok
"""


def _rss(*bodies: str) -> bytes:
    items = []
    for index, body in enumerate(bodies, start=1):
        items.append(
            f"""
            <item>
              <guid>{index}</guid>
              <link>https://alpha.example/a/{index}</link>
              <title>Новость {index}</title>
              <description>{body}</description>
            </item>
            """
        )
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<rss version='2.0'><channel><title>Альфа</title>"
        + "".join(items)
        + "</channel></rss>"
    )
    return xml.encode()


class _Keep:
    def extract(self, html: str, url: str) -> str | None:
        if "Полный текст страницы" not in html:
            return None
        return "Полный текст страницы. " * 40


def test_dead_domain_is_paused_and_links_stay_queued(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=True)
    settings.http.fulltext_retries = 0
    settings.http.fulltext_concurrency = 1
    settings.http.per_host_concurrency = 1
    settings.collector.breaker_failures = 2
    settings.collector.breaker_pause_seconds = 3600
    session = open_session(settings)
    hits = {"page": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss.xml":
            return httpx.Response(200, content=_rss("анонс один", "анонс два", "анонс три", "анонс четыре"))
        hits["page"] += 1
        return httpx.Response(503, text="down")

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await collect_enabled(settings, session, client=client)
            return await drain_fulltext(settings, session, client=client, extractor=_Keep())

    try:
        report = asyncio.run(run())
        assert hits["page"] == 2
        assert report.failed == 2
        assert report.skipped == 2
        assert report.breaker_domains == 1
        rows = session.query(Article).order_by(Article.id).all()
        assert sorted(row.fulltext_attempts for row in rows) == [0, 0, 1, 1]
        assert all(row.fulltext_status == "pending" for row in rows)
        assert "alpha.example" in report.opened
    finally:
        session.close()


def test_failed_page_waits_for_backoff_then_retries(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=True)
    settings.http.fulltext_retries = 0
    settings.collector.fulltext_retry_seconds = 3600
    settings.collector.breaker_failures = 10
    session = open_session(settings)
    hits = {"page": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss.xml":
            return httpx.Response(200, content=_rss("короткий анонс"))
        hits["page"] += 1
        return httpx.Response(404, text="gone")

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await collect_enabled(settings, session, client=client)
            first = await drain_fulltext(settings, session, client=client, extractor=_Keep())
            second = await drain_fulltext(settings, session, client=client, extractor=_Keep())
            article = session.query(Article).one()
            article.fulltext_next_at = utcnow()
            session.commit()
            third = await drain_fulltext(settings, session, client=client, extractor=_Keep())
            return first, second, third

    try:
        first, second, third = asyncio.run(run())
        assert hits["page"] == 2
        assert first.failed == 1
        assert second.checked == 0
        assert third.failed == 1
        article = session.query(Article).one()
        assert article.fulltext_attempts == 2
        assert article.category is None
        assert article.text == "короткий анонс"
    finally:
        session.close()


def test_retry_failed_resets_next_at(tmp_path):
    from datetime import timedelta

    from fast_parser.rss.fulltext import _force_retry, drain_fulltext

    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=True)
    settings.http.fulltext_retries = 0
    settings.collector.fulltext_max_attempts = 5
    session = open_session(settings)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss.xml":
            return httpx.Response(200, content=_rss("короткий анонс"))
        return httpx.Response(
            200,
            text="<html><body><p>Полный текст страницы. " + ("слово " * 80) + "</p></body></html>",
        )

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await collect_enabled(settings, session, client=client)
            article = session.query(Article).one()
            article.fulltext_status = "failed"
            article.fulltext_error = "антибот"
            article.fulltext_attempts = 2
            article.fulltext_next_at = utcnow() + timedelta(days=30)
            session.commit()
            # Without force, due-queue skips future next_at.
            idle = await drain_fulltext(settings, session, client=client, extractor=_Keep())
            assert idle.checked == 0
            _force_retry(session, settings, include_failed=True, since=None, source_id=None, limit=None, article_ids=None)
            session.commit()
            return await drain_fulltext(settings, session, client=client, extractor=_Keep())

    try:
        report = asyncio.run(run())
        article = session.query(Article).one()
        assert report.ok == 1
        assert article.fulltext_status == "ok"
        assert article.content_origin == "extracted"
        assert "Полный текст" in article.text
    finally:
        session.close()


def test_extracted_text_clears_stale_category(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=True)
    settings.http.fulltext_retries = 0
    session = open_session(settings)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss.xml":
            return httpx.Response(200, content=_rss("короткий анонс"))
        html = "<html><body><p>Полный текст страницы. Подробности решения.</p></body></html>"
        return httpx.Response(200, text=html)

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await collect_enabled(settings, session, client=client)
            article = session.query(Article).one()
            article.category = "Экономика"
            article.sentiment = "neutral"
            article.pipeline_status = "processed"
            session.commit()
            await drain_fulltext(settings, session, client=client, extractor=_Keep())

    try:
        asyncio.run(run())
        article = session.query(Article).one()
        assert article.fulltext_status == "ok"
        assert article.content_origin == "extracted"
        assert article.category is None
        assert article.sentiment is None
        assert article.pipeline_status == "pending"
        assert article.text.startswith("Полный текст страницы.")
    finally:
        session.close()


def test_yandex_full_text_is_stored_without_opening_the_page(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=True)
    session = open_session(settings)
    body = "В Иркутске поставили новые контейнерные площадки для мусора. " * 12
    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:yandex="http://news.yandex.ru">
      <channel><item>
        <guid>1</guid>
        <link>https://alpha.example/a/1</link>
        <title>Площадки</title>
        <description>Коротко.</description>
        <yandex:full-text>&lt;p&gt;{body}&lt;/p&gt;</yandex:full-text>
      </item></channel>
    </rss>""".encode()
    hits = {"page": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss.xml":
            return httpx.Response(200, content=rss)
        hits["page"] += 1
        return httpx.Response(200, text="page")

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await collect_enabled(settings, session, client=client)
            await drain_fulltext(settings, session, client=client)

    try:
        asyncio.run(run())
        article = session.query(Article).one()
        assert hits["page"] == 0
        assert article.fulltext_status == "ok"
        assert article.content_origin == "rss"
        assert "контейнерные площадки" in article.text
    finally:
        session.close()
