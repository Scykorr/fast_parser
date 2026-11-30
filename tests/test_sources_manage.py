"""Source detect, HTML listing, enable/disable/remove."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from fast_parser.html_site.article import extract_article
from fast_parser.html_site.listing import discover_article_links
from fast_parser.models import Feed, Source
from fast_parser.source_detect import DetectedSource, _telegram, _vk
from fast_parser.source_manage import add_source, coverage_stats, remove_source, set_enabled
from fast_parser.timeutil import utcnow
from fast_parser.web.app import create_app

from conftest import settings_for

FIXTURES = Path(__file__).parent / "fixtures"

CATALOG = """
sources:
  - id: alpha
    name: Альфа
    type: газета
    role: media
    site: https://alpha.example
    status: ok
    region: Адыгея
    region_code: "01"
    federal_district: Южный
    rss:
      - url: https://alpha.example/rss.xml
        check: ok
"""


def test_detect_telegram_and_vk():
    tg = _telegram("https://t.me/s/example_channel")
    assert tg is not None
    assert tg.kind == "telegram"
    assert tg.telegram_username == "@example_channel"
    vk = _vk("https://vk.com/public123")
    assert vk is not None
    assert vk.kind == "vk"
    assert vk.vk_screen_name == "public123"


def test_html_listing_and_article_fixtures():
    listing = (FIXTURES / "html_news_list.html").read_text(encoding="utf-8")
    links = discover_article_links("https://region.example/news/", listing)
    urls = [u for u, _ in links]
    assert any("budget-approved" in u for u in urls)
    assert all("/tag/" not in u for u in urls)
    html = (FIXTURES / "html_article.html").read_text(encoding="utf-8")
    article = extract_article("https://region.example/news/2026/11/30/budget-approved/", html)
    assert "Бюджет" in article.title
    assert article.published_at is not None
    assert article.authors
    assert "образование" in article.text


def test_add_enable_disable_remove_survives_resync(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    settings.user_sources_path = tmp_path / "sources_user.yaml"
    client = TestClient(create_app(settings))
    # Seed via manage API path (manual DetectedSource for offline)
    from fast_parser.db import init_db

    factory = init_db(settings.database.url)
    session = factory()
    try:
        detected = DetectedSource(
            kind="html",
            url="https://city.example/news/",
            site="https://city.example",
            suggested_id="city_news",
            suggested_name="Городские новости",
            suggested_type="городское",
            suggested_role="media",
            region="Адыгея",
            region_code="01",
            federal_district="Южный",
            html_list_url="https://city.example/news/",
            preview=[],
        )
        result = add_source(session, settings, url=detected.url, detected=detected, enable=True)
        assert result.source_id == "city_news"
        row = session.get(Source, "city_news")
        assert row is not None
        assert row.html_check == "ok"
        set_enabled(session, "city_news", False)
        assert session.get(Source, "city_news").status == "disabled"
        set_enabled(session, "city_news", True)
        remove_source(session, "alpha", delete_articles=False)
        assert session.get(Source, "alpha").status == "disabled"
    finally:
        session.close()

    # Resync must not resurrect deleted catalog source
    client2 = TestClient(create_app(settings))
    page = client2.get("/sources")
    assert page.status_code == 200
    assert "Добавить по ссылке" in page.text
    factory = init_db(settings.database.url)
    session = factory()
    try:
        assert session.get(Source, "alpha").status == "disabled"
        assert session.get(Source, "city_news") is not None
        stats = coverage_stats(session)
        assert stats["subjects"] == 89
    finally:
        session.close()


def test_sources_preview_form_renders(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    client = TestClient(create_app(settings))
    page = client.get("/sources")
    assert page.status_code == 200
    assert 'action="/sources/preview"' in page.text
    assert "Добавить по ссылке" in page.text
