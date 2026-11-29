from datetime import datetime, timezone
from pathlib import Path

from fast_parser.models import Article, VkCursor
from fast_parser.rss.parser import ParsedItem
from fast_parser.storage import upsert_article
from fast_parser.vk.collect import collect_vk
from fast_parser.vk.posts import acceptable, to_item, wall_url
from fast_parser.vk.web import parse_mvk_html, parse_widget_html

from conftest import settings_for

WIDGET = """
<div class="wcommunity_name"><a class="wcommunity_name_link" href="https://vk.com/tassagency">ТАСС</a></div>
<div class="wcommunity_post">
  <a class="wcommunity_post_date" href="/wall-26284064_10">27 November 2026 at 3:14</a>
  <div class="wall_post_text" data-testid="wall_post_text">Коротко</div>
</div>
<div class="wcommunity_post">
  <a class="wcommunity_post_date" href="/wall-26284064_11">27 November 2026 at 4:00</a>
  <div class="wall_post_text" data-testid="wall_post_text">#реклама Купите курс по промокоду</div>
</div>
<div class="wcommunity_post">
  <a class="wcommunity_post_date" href="/wall-26284064_12">27 November 2026 at 5:00</a>
  <div class="wall_post_text" data-testid="wall_post_text">Центробанк повысил ключевую ставку из-за роста цен.
Подробности на https://tass.ru/ekonomika/1</div>
</div>
"""

MVK_EMPTY = """
<title>ВКонтакте | ВКонтакте</title>
<script>window.vk = {"id":0};</script>
"""


def test_widget_keeps_news_and_mvk_shell_is_empty():
    wall = parse_widget_html(WIDGET, group_id=26284064)
    assert wall.alive
    assert wall.title == "ТАСС"
    assert wall.screen_name == "tassagency"
    assert [post.post_id for post in wall.posts] == [10, 11, 12]
    news = wall.posts[-1]
    assert "ключевую ставку" in news.text
    assert news.links == ["https://tass.ru/ekonomika/1"]
    assert not acceptable(wall.posts[0].text)
    assert not acceptable(wall.posts[1].text)
    assert acceptable(news.text)
    empty = parse_mvk_html(MVK_EMPTY, screen_name="tassagency")
    assert empty.alive is False
    assert empty.posts == []


def test_wall_url_and_item_origin():
    assert wall_url(owner_id=-26284064, post_id=12) == "https://vk.com/wall-26284064_12"
    item = to_item(
        owner_id=-26284064,
        post_id=12,
        text="Новость про ставку и инфляцию в релизе банка сегодня.",
        published_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
        screen_name="tassagency",
    )
    assert item.origin == "vk"
    assert item.url.endswith("wall-26284064_12")


def test_collect_catches_up_checkpoint_and_since(tmp_path, monkeypatch):
    settings = settings_for(
        tmp_path,
        """
sources:
  - id: tass
    name: ТАСС
    type: федеральное_агентство
    role: media
    site: https://tass.ru
    status: ok
    vk:
      screen_name: tassagency
      group_id: 26284064
      title: ТАСС
      check: ok
    rss: []
""",
    )
    settings.vk.enabled = True
    settings.vk.use_api = False
    settings.vk.pause_seconds = 0
    from fast_parser.service import open_session

    session = open_session(settings)
    upsert_article(
        session,
        source_id="tass",
        feed_id=None,
        item=ParsedItem(
            guid="rss-1",
            url="https://tass.ru/ekonomika/1",
            title="Ставка",
            summary="",
            text="Полный текст rss про ставку и инфляцию в релизе банка.",
            authors=[],
            published_at=datetime(2026, 11, 22, tzinfo=timezone.utc),
            origin="rss",
        ),
        language="ru",
    )
    session.commit()

    def fake_fetch(source, *, last_id, limit, token):
        assert token is None
        assert last_id == 0
        from fast_parser.vk.api import VkPost

        return [
            VkPost(
                owner_id=-26284064,
                post_id=10,
                text="Коротко",
                published_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
            ),
            VkPost(
                owner_id=-26284064,
                post_id=11,
                text="#реклама Купите курс уже сегодня по промокоду",
                published_at=datetime(2026, 11, 21, tzinfo=timezone.utc),
            ),
            VkPost(
                owner_id=-26284064,
                post_id=12,
                text="Центробанк повысил ключевую ставку из-за роста цен. https://tass.ru/ekonomika/1",
                published_at=datetime(2026, 11, 22, tzinfo=timezone.utc),
                links=["https://tass.ru/ekonomika/1"],
            ),
            VkPost(
                owner_id=-26284064,
                post_id=13,
                text="Новая публикация про бюджет и расходы на текущий год в регионе.",
                published_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
            ),
        ]

    monkeypatch.setattr("fast_parser.vk.collect._fetch", fake_fetch)
    stats = collect_vk(
        settings,
        session,
        since=datetime(2026, 11, 21, tzinfo=timezone.utc),
        web_only=True,
    )
    cursor = session.get(VkCursor, "tass")
    articles = list(session.query(Article).filter(Article.content_origin == "vk"))
    session.close()

    assert stats.mode == "web"
    assert stats.new == 1
    assert stats.duplicate >= 1
    assert stats.skipped >= 1
    assert cursor is not None
    assert cursor.last_post_id == 13
    assert len(articles) == 1
    assert articles[0].url == "https://vk.com/wall-26284064_13"


def test_catalog_vk_file_loads():
    from fast_parser.catalog import load_catalog
    from conftest import ROOT

    catalog = load_catalog(ROOT / "config" / "sources_vk.yaml")
    assert len(catalog.sources) >= 15
    assert all(source.vk and source.vk.check == "ok" for source in catalog.sources)
    assert all(source.vk.group_id for source in catalog.sources)
