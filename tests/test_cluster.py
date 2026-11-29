from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from fast_parser.cli import main
from fast_parser.cluster import (
    ClusterSettings,
    evaluate_pairs,
    event_stats,
    run_clustering,
)
from fast_parser.credibility import assess, refresh_risk, weights_from_settings
from fast_parser.digest import build_digest
from fast_parser.models import Feed
from fast_parser.rss.parser import ParsedItem
from fast_parser.service import open_session
from fast_parser.storage import upsert_article
from fast_parser.web.app import create_app

from conftest import settings_for

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]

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
    rss:
      - url: https://alpha.example/rss.xml
        check: ok
  - id: beta
    name: Бета
    type: test
    site: https://beta.example
    status: ok
    role: media
    region: Город Москва
    region_code: "77"
    rss:
      - url: https://beta.example/rss.xml
        check: ok
  - id: gamma
    name: Гамма
    type: test
    site: https://gamma.example
    status: ok
    role: media
    region: Город Москва
    region_code: "77"
    rss:
      - url: https://gamma.example/rss.xml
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


def _seed_similar(settings, stamp: datetime):
    session = open_session(settings)
    try:
        feeds = {f.source_id: f for f in session.query(Feed).all()}
        upsert_article(
            session,
            source_id="alpha",
            feed_id=feeds["alpha"].id,
            item=_item(
                "https://alpha.example/metro",
                "В Москве открыли станцию метро",
                "В столице запустили новую станцию Большой кольцевой линии. Пассажиры уже пользуются ею.",
                published=stamp,
            ),
            language="ru",
        )
        upsert_article(
            session,
            source_id="beta",
            feed_id=feeds["beta"].id,
            item=_item(
                "https://beta.example/metro",
                "Открыта новая станция БКЛ в Москве",
                "Новую станцию Большой кольцевой линии метро открыли в Москве. Первые пассажиры проехали уже сегодня.",
                published=stamp + timedelta(hours=1),
            ),
            language="ru",
        )
        upsert_article(
            session,
            source_id="gamma",
            feed_id=feeds["gamma"].id,
            item=_item(
                "https://gamma.example/fire",
                "Пожар на складе в Казани",
                "На складе в Казани произошёл крупный пожар, эвакуированы сотрудники. Площадь возгорания около 500 квадратных метров.",
                published=stamp + timedelta(hours=2),
            ),
            language="ru",
        )
        session.commit()
    finally:
        session.close()


def test_cluster_merges_similar_and_keeps_distinct(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    stamp = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed_similar(settings, stamp)
    session = open_session(settings)
    try:
        before = event_stats(session)
        assert before["events"] == 0
        cfg = ClusterSettings(use_embeddings=False, threshold_lexical=0.50, window_hours=48)
        report = run_clustering(session, cfg=cfg, rebuild=True)
        assert report.assigned == 3
        assert report.events >= 2
        assert report.multi_source_events >= 1
        from fast_parser.models import Article

        articles = list(session.scalars(__import__("sqlalchemy").select(Article)))
        by_title = {a.title: a.event_id for a in articles}
        assert by_title["В Москве открыли станцию метро"] == by_title["Открыта новая станция БКЛ в Москве"]
        assert by_title["Пожар на складе в Казани"] != by_title["В Москве открыли станцию метро"]
    finally:
        session.close()


def test_digest_uses_event_id(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    _seed_similar(settings, stamp)
    session = open_session(settings)
    try:
        run_clustering(
            session,
            cfg=ClusterSettings(use_embeddings=False, threshold_lexical=0.50),
            rebuild=True,
        )
        report = build_digest(session, day=stamp.date(), region="Город Москва")
        multi = [c for c in report.clusters if c.source_count >= 2]
        assert multi
        assert any(c.event_id for c in multi)
    finally:
        session.close()


def test_event_page_and_feed_link(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    _seed_similar(settings, stamp)
    session = open_session(settings)
    try:
        run_clustering(
            session,
            cfg=ClusterSettings(use_embeddings=False, threshold_lexical=0.50),
            rebuild=True,
        )
        from collections import Counter

        from fast_parser.models import Article
        from sqlalchemy import select

        counts = Counter(
            session.scalars(select(Article.event_id).where(Article.event_id.is_not(None)))
        )
        event_id = max(counts, key=counts.get)
        assert counts[event_id] >= 2
    finally:
        session.close()
    client = TestClient(create_app(settings))
    feed = client.get("/")
    assert feed.status_code == 200
    assert "ещё" in feed.text
    page = client.get(f"/events/{event_id}")
    assert page.status_code == 200
    assert "метро" in page.text.casefold() or "станции" in page.text.casefold() or "бкл" in page.text.casefold()


def test_cluster_cli_and_eval(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    _seed_similar(settings, stamp)
    assert (
        main(
            [
                "--config",
                str(tmp_path / "settings.yaml"),
                "cluster",
                "--rebuild",
                "--no-embeddings",
                "--threshold",
                "0.50",
            ]
        )
        == 0
    )
    pairs = ROOT / "eval" / "cluster_pairs.jsonl"
    result = evaluate_pairs(pairs, cfg=ClusterSettings(use_embeddings=False, threshold_lexical=0.50))
    assert result["pairs"] >= 10
    assert result["precision"] >= 0.9
    # Prefer not merging distinct events: precision over recall.
    assert result["fp"] == 0
    assert result["recall"] >= 0.4
    assert (
        main(
            [
                "--config",
                str(tmp_path / "settings.yaml"),
                "cluster",
                "--eval",
                str(pairs),
                "--no-embeddings",
                "--stats-only",
            ]
        )
        == 0
    )


def test_risk_not_worse_with_events(tmp_path):
    """Event clustering must not flip a clear ok article into possible."""
    settings = settings_for(tmp_path, CATALOG, pipeline_enabled=True)
    stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    session = open_session(settings)
    try:
        feeds = {f.source_id: f for f in session.query(Feed).all()}
        upsert_article(
            session,
            source_id="alpha",
            feed_id=feeds["alpha"].id,
            item=_item(
                "https://alpha.example/ok",
                "В регионе открыли школу",
                "В регионе торжественно открыли новую школу на 500 мест. На церемонии выступил губернатор.",
                published=stamp,
            ),
            language="ru",
        )
        upsert_article(
            session,
            source_id="beta",
            feed_id=feeds["beta"].id,
            item=_item(
                "https://beta.example/ok",
                "Открыта школа на 500 мест",
                "Новую школу на 500 мест открыли в регионе. Губернатор поздравил учителей и учеников.",
                published=stamp + timedelta(hours=1),
            ),
            language="ru",
        )
        session.commit()
        run_clustering(
            session,
            cfg=ClusterSettings(use_embeddings=False, threshold_lexical=0.5),
            rebuild=True,
        )
        weights = weights_from_settings(settings)
        refresh_risk(session, weights=weights)
        from fast_parser.models import Article
        from sqlalchemy import select

        labels = [label for label in session.scalars(select(Article.fake_label)) if label]
        assert "possible" not in labels
        article = session.scalars(select(Article)).first()
        risk = assess(
            title=article.title or "",
            text=article.text or "",
            source_count=2,
            official=False,
            origin="rss",
            role="media",
            weights=weights,
        )
        assert risk.label != "possible"
    finally:
        session.close()
