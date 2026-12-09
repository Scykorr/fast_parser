from datetime import datetime, timezone

from fastapi.testclient import TestClient

from fast_parser.cli import main
from fast_parser.export_jobs import SYNC_ROW_THRESHOLD, list_recent_exports
from fast_parser.export_xlsx import count_filtered_articles, export_filename
from fast_parser.models import Feed
from fast_parser.rss.parser import ParsedItem
from fast_parser.search_filters import ArticleFilters, parse_filters
from fast_parser.service import open_session
from fast_parser.storage import upsert_article
from fast_parser.web.app import create_app

from conftest import settings_for

UTC = timezone.utc

CATALOG = """
sources:
  - id: alpha
    name: Альфа
    type: test
    site: https://alpha.example
    status: ok
    role: media
    region: Город Москва
    region_code: "77"
    federal_district: Центральный
    rss:
      - url: https://alpha.example/rss.xml
        check: ok
  - id: beta
    name: Бета
    type: test
    site: https://beta.example
    status: ok
    role: public
    region: Город Санкт-Петербург
    region_code: "78"
    federal_district: Северо-Западный
    rss:
      - url: https://beta.example/rss.xml
        check: ok
"""


def _item(url: str, title: str, text: str, *, published) -> ParsedItem:
    return ParsedItem(
        guid=url,
        url=url,
        title=title,
        summary=text[:40],
        text=text,
        authors=["Редакция"],
        published_at=published,
    )


def _seed(settings, n: int = 6):
    session = open_session(settings)
    try:
        feeds = {feed.source_id: feed for feed in session.query(Feed).all()}
        stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        for index in range(n):
            source_id = "alpha" if index % 2 == 0 else "beta"
            result = upsert_article(
                session,
                source_id=source_id,
                feed_id=feeds[source_id].id,
                item=_item(
                    f"https://{source_id}.example/n{index}",
                    f"Новость {index}",
                    f"Текст новости {index}. Ещё предложение.",
                    published=stamp,
                ),
                language="ru",
            )
            result.article.category = "экономика"
            result.article.sentiment = "neutral"
            result.article.content_origin = "rss"
            result.article.fulltext_status = "ok"
        session.commit()
    finally:
        session.close()


def test_role_filter_and_limit_count(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=6)
    session = open_session(settings)
    try:
        all_rows = count_filtered_articles(session, ArticleFilters(limit=10**9))
        assert all_rows == 6
        media = count_filtered_articles(session, ArticleFilters(roles=["media"], limit=10**9))
        assert media == 3
        limited = count_filtered_articles(session, ArticleFilters(roles=["media"], limit=2))
        assert limited == 2
    finally:
        session.close()


def test_export_page_preview_and_download(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=4)
    client = TestClient(create_app(settings))
    page = client.get("/export?region=Город%20Москва")
    assert page.status_code == 200
    assert "Скачать Excel" in page.text
    assert "Количество новостей" in page.text
    assert "По фильтрам найдено" in page.text
    assert "Будет выгружено" in page.text
    preview = client.get("/export/preview?region=Город%20Москва&limit=2")
    assert preview.status_code == 200
    assert "По фильтрам найдено" in preview.text
    assert "Будет выгружено" in preview.text
    assert "лимит 2" in preview.text

    # Feed button points to /export
    feed = client.get("/")
    assert 'href="/export?' in feed.text or 'href="/export"' in feed.text

    response = client.post(
        "/export/run",
        data={
            "region": "Город Москва",
            "limit": "2",
            "format": "xlsx",
            "include_text": "yes",
            "sort": "date",
        },
    )
    assert response.status_code == 200
    assert "spreadsheetml" in response.headers.get("content-type", "")
    assert list_recent_exports(settings)


def test_export_limit_validation_and_oversize(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=6)
    client = TestClient(create_app(settings))

    bad = client.post(
        "/export/run",
        data={"limit": "abc", "format": "xlsx", "include_text": "yes", "sort": "date"},
    )
    assert bad.status_code == 422
    assert "целым числом" in bad.text

    zero = client.post(
        "/export/run",
        data={"limit": "0", "format": "xlsx", "include_text": "yes", "sort": "date"},
    )
    assert zero.status_code == 422
    assert "больше нуля" in zero.text

    # Limit larger than matched → export all matched, no error.
    oversized = client.post(
        "/export/run",
        data={"limit": "5000", "format": "xlsx", "include_text": "yes", "sort": "date"},
    )
    assert oversized.status_code == 200
    assert "spreadsheetml" in oversized.headers.get("content-type", "")


def test_cli_limit_order_role(tmp_path, capsys):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=6)
    out = tmp_path / "role.xlsx"
    code = main(
        [
            "--config",
            str(tmp_path / "settings.yaml"),
            "export-xlsx",
            "--out",
            str(out),
            "--role",
            "public",
            "--limit",
            "2",
            "--order",
            "date",
        ]
    )
    assert code == 0
    assert out.exists()
    filters = parse_filters({"role": ["public"], "limit": 2}, limit=2)
    assert filters.roles == ["public"]
    name = export_filename(ArticleFilters(regions=["Город Москва"], limit=10), fmt="xlsx")
    assert "Москва" in name or "Gorod" in name or "export" in name

    bad = main(
        [
            "--config",
            str(tmp_path / "settings.yaml"),
            "export-xlsx",
            "--out",
            str(tmp_path / "bad.xlsx"),
            "--limit",
            "-3",
        ]
    )
    assert bad == 2
    err = capsys.readouterr().err
    assert "--limit" in err


def test_filename_and_background_threshold_constant():
    assert SYNC_ROW_THRESHOLD >= 1000
    filters = ArticleFilters(date_from=__import__("datetime").date(2026, 11, 1), limit=100, channels=["rss"])
    name = export_filename(filters, fmt="csv")
    assert name.endswith(".csv")
    assert "2026-11-01" in name
