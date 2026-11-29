from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from fast_parser.models import Feed
from fast_parser.rss.parser import ParsedItem
from fast_parser.search_filters import ArticleFilters
from fast_parser.service import open_session
from fast_parser.storage import upsert_article
from fast_parser.trends import build_trends, export_trends_csv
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
    region: Республика Татарстан
    region_code: "16"
    federal_district: Приволжский
    rss:
      - url: https://beta.example/rss.xml
        check: ok
"""


def _item(url: str, title: str, text: str, *, published) -> ParsedItem:
    return ParsedItem(
        guid=url,
        url=url,
        title=title,
        summary=text,
        text=text,
        authors=["Редакция"],
        published_at=published,
    )


def _seed(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    session = open_session(settings)
    try:
        feeds = {f.source_id: f for f in session.query(Feed).all()}
        base = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        specs = [
            ("alpha", "m1", "Метро", "экономика", "negative", None, "rss", base),
            ("beta", "m2", "Метро 2", "экономика", "neutral", None, "rss", base + timedelta(days=1)),
            ("beta", "t1", "Слух", "общество", "negative", "possible", "telegram", base + timedelta(days=1)),
            ("beta", "t2", "Ещё слух", "общество", "negative", "review", "telegram", base + timedelta(days=2)),
            ("alpha", "s1", "Спорт", "спорт", "positive", None, "rss", base + timedelta(days=3)),
        ]
        for source_id, slug, title, category, sentiment, fake, origin, stamp in specs:
            result = upsert_article(
                session,
                source_id=source_id,
                feed_id=feeds[source_id].id,
                item=_item(f"https://{source_id}.example/{slug}", title, f"Текст {title}", published=stamp),
                language="ru",
            )
            article = result.article
            article.category = category
            article.sentiment = sentiment
            article.fake_label = fake
            article.content_origin = origin
            if fake:
                article.extra = {
                    "risk": {
                        "score": 0.6,
                        "label": fake,
                        "reasons": ["та же новость в 2 анонимных/public Telegram/VK, без официального подтверждения"],
                    }
                }
            if slug in {"m1", "m2"}:
                article.event_id = "evtmetro01"
        session.commit()
    finally:
        session.close()
    return settings


def test_build_trends_series_and_regions(tmp_path):
    settings = _seed(tmp_path)
    session = open_session(settings)
    try:
        report = build_trends(
            session,
            ArticleFilters(date_from=datetime(2026, 11, 20).date(), date_to=datetime(2026, 11, 30).date()),
        )
        assert report.articles == 5
        assert report.grain == "day"
        assert report.buckets
        assert report.totals["possible"] >= 1
        assert report.totals["injections"] >= 1
        assert report.totals["multi_source_events"] >= 1
        assert any(r.region == "Город Москва" for r in report.top_regions)
        csv_bytes = export_trends_csv(report)
        assert csv_bytes.startswith(b"\xef\xbb\xbf") or b"bucket" in csv_bytes
        assert b"events" in csv_bytes or "events".encode() in csv_bytes
    finally:
        session.close()


def test_trends_page_api_and_exports(tmp_path):
    settings = _seed(tmp_path)
    client = TestClient(create_app(settings))
    page = client.get("/trends?period=30d")
    assert page.status_code == 200
    assert "Тренды" in page.text
    assert "chart-sentiment" in page.text
    assert "/static/uPlot.iife.min.js" in page.text

    api = client.get("/api/trends?date_from=2026-11-20&date_to=2026-11-30")
    assert api.status_code == 200
    payload = api.json()
    assert payload["articles"] == 5
    assert "by_sentiment" in payload
    assert "heat" in payload

    csv_resp = client.get("/trends.csv?date_from=2026-11-20&date_to=2026-11-30")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]

    xlsx = client.get("/trends.xlsx?date_from=2026-11-20&date_to=2026-11-30")
    assert xlsx.status_code == 200
    assert "spreadsheetml" in xlsx.headers["content-type"]


def test_week_grain_for_long_range(tmp_path):
    settings = _seed(tmp_path)
    session = open_session(settings)
    try:
        # Stretch dates so span >= 60 days forces week grain.
        report = build_trends(
            session,
            ArticleFilters(date_from=datetime(2026, 9, 1).date(), date_to=datetime(2026, 11, 30).date()),
        )
        assert report.grain == "week"
    finally:
        session.close()
