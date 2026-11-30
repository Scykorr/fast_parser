"""SQLite WAL / busy_timeout and feed latency while a writer runs."""

from __future__ import annotations

import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import text

from fast_parser.db import init_db, make_engine
from fast_parser.models import Article, Feed, Source
from fast_parser.timeutil import utcnow
from fast_parser.web.app import create_app

from conftest import settings_for

CATALOG = """
sources:
  - id: alpha
    name: Альфа
    type: газета
    site: https://alpha.example
    status: ok
    region: Адыгея
    region_code: "01"
    federal_district: Южный
    rss: []
  - id: beta
    name: Бета
    type: агентство
    site: https://beta.example
    status: ok
    region: Башкортостан
    region_code: "02"
    federal_district: Приволжский
    rss: []
"""


def test_sqlite_wal_and_busy_timeout(tmp_path):
    db = tmp_path / "wal.sqlite"
    url = f"sqlite:///{db.as_posix()}"
    engine = make_engine(url)
    with engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        timeout = conn.execute(text("PRAGMA busy_timeout")).scalar()
    assert str(mode).lower() == "wal"
    assert int(timeout) >= 15_000


def test_filter_indexes_exist_after_init(tmp_path):
    db = tmp_path / "idx.sqlite"
    factory = init_db(f"sqlite:///{db.as_posix()}")
    session = factory()
    try:
        rows = session.execute(text("PRAGMA index_list('articles')")).fetchall()
        names = {row[1] for row in rows}
        needed = {
            "ix_articles_published_at",
            "ix_articles_source_id",
            "ix_articles_category",
            "ix_articles_sentiment",
            "ix_articles_fake_label",
            "ix_articles_event_id",
            "ix_articles_region_id",
        }
        assert needed <= names, f"missing {needed - names}"
    finally:
        session.close()


def test_combined_filters_with_event_id(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    factory = init_db(settings.database.url)
    session = factory()
    now = datetime.now(timezone.utc)
    try:
        for source_id, region, code, district in (
            ("alpha", "Адыгея", "01", "Южный"),
            ("beta", "Башкортостан", "02", "Приволжский"),
        ):
            session.merge(
                Source(
                    id=source_id,
                    name=source_id,
                    type="газета",
                    site=f"https://{source_id}.example",
                    status="ok",
                    region=region,
                    region_code=code,
                    federal_district=district,
                    updated_at=utcnow(),
                )
            )
        feed = Feed(source_id="alpha", url="https://alpha.example/rss", enabled=True)
        session.add(feed)
        session.flush()
        for i in range(3):
            session.add(
                Article(
                    source_id="alpha" if i < 2 else "beta",
                    feed_id=feed.id,
                    url=f"https://alpha.example/{i}",
                    canonical_url=f"https://alpha.example/{i}",
                    content_hash=f"h{i}",
                    title=f"Новость {i}",
                    text="Текст " * 40,
                    published_at=now - timedelta(hours=i),
                    fetched_at=now,
                    updated_at=now,
                    category="Экономика" if i != 2 else "Спорт",
                    sentiment="negative" if i == 0 else "neutral",
                    fake_label="possible" if i == 0 else None,
                    event_id="evtA" if i < 2 else "evtB",
                    region_id=1,
                    pipeline_status="processed",
                    language="ru",
                    domain="alpha.example",
                    content_origin="rss",
                    text_length=200,
                )
            )
        session.commit()
    finally:
        session.close()

    client = TestClient(create_app(settings))
    combo = client.get(
        "/api/articles",
        params={
            "source_id": "alpha",
            "region": "Адыгея",
            "category": "Экономика",
            "sentiment": "negative",
            "fake_label": "possible",
            "event_id": "evtA",
            "period": "7d",
        },
    )
    assert combo.status_code == 200
    body = combo.json()
    assert body["total"] == 1
    assert body["items"][0]["title"] == "Новость 0"


def test_feed_stays_fast_during_background_writes(tmp_path):
    """While a writer mimics collect (short commits), filtered feed stays under ~300 ms."""
    settings = settings_for(tmp_path, CATALOG)
    factory = init_db(settings.database.url)
    session = factory()
    now = datetime.now(timezone.utc)
    try:
        for source_id in ("alpha", "beta"):
            session.merge(
                Source(
                    id=source_id,
                    name=source_id,
                    type="газета",
                    site=f"https://{source_id}.example",
                    status="ok",
                    region="Адыгея" if source_id == "alpha" else "Башкортостан",
                    region_code="01" if source_id == "alpha" else "02",
                    federal_district="Южный" if source_id == "alpha" else "Приволжский",
                    updated_at=utcnow(),
                )
            )
        feed = Feed(source_id="alpha", url="https://alpha.example/rss", enabled=True)
        session.add(feed)
        session.flush()
        batch = []
        for i in range(2500):
            batch.append(
                Article(
                    source_id="alpha" if i % 2 == 0 else "beta",
                    feed_id=feed.id,
                    url=f"https://ex.example/a/{i}",
                    canonical_url=f"https://ex.example/a/{i}",
                    content_hash=f"hash{i}",
                    title=f"Заголовок {i}",
                    text=("Текст новости. " * 20) + str(i),
                    published_at=now - timedelta(minutes=i),
                    fetched_at=now,
                    updated_at=now,
                    category="Экономика" if i % 3 else "Политика",
                    sentiment=["negative", "neutral", "positive"][i % 3],
                    fake_label="possible" if i % 17 == 0 else None,
                    event_id=f"evt{i // 5}",
                    region_id=1 if i % 2 == 0 else 2,
                    pipeline_status="processed",
                    language="ru",
                    domain="ex.example",
                    content_origin="rss",
                    text_length=280,
                )
            )
            if len(batch) >= 500:
                session.add_all(batch)
                session.commit()
                batch.clear()
        if batch:
            session.add_all(batch)
            session.commit()
    finally:
        session.close()

    stop = threading.Event()

    def writer() -> None:
        wsession = factory()
        n = 0
        try:
            while not stop.is_set():
                n += 1
                wsession.add(
                    Article(
                        source_id="alpha",
                        feed_id=None,
                        url=f"https://ex.example/w/{n}",
                        canonical_url=f"https://ex.example/w/{n}",
                        content_hash=f"whash{n}",
                        title=f"Пишем {n}",
                        text="Фоновая запись во время чтения ленты.",
                        published_at=utcnow(),
                        fetched_at=utcnow(),
                        updated_at=utcnow(),
                        category="Экономика",
                        sentiment="neutral",
                        pipeline_status="pending",
                        language="ru",
                        domain="ex.example",
                        content_origin="rss",
                        text_length=40,
                    )
                )
                wsession.commit()
                time.sleep(0.002)
        finally:
            wsession.close()

    thread = threading.Thread(target=writer, name="fake-collect", daemon=True)
    thread.start()
    client = TestClient(create_app(settings))
    samples: list[float] = []
    try:
        # Warm-up
        client.get("/api/articles", params={"limit": 50})
        for _ in range(25):
            started = time.perf_counter()
            response = client.get(
                "/api/articles",
                params={
                    "category": "Экономика",
                    "sentiment": "negative",
                    "fake_label": "possible",
                    "region_code": "01",
                    "period": "30d",
                    "limit": 50,
                },
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            assert response.status_code == 200
            samples.append(elapsed_ms)
            page = client.get("/", params={"category": "Экономика", "period": "7d", "limit": 50})
            assert page.status_code == 200
            trends = client.get("/trends", params={"period": "7d"})
            assert trends.status_code == 200
    finally:
        stop.set()
        thread.join(timeout=5)

    p50 = statistics.median(samples)
    p95 = sorted(samples)[int(len(samples) * 0.95) - 1]
    mean = statistics.mean(samples)
    # Soft ceiling: ~300 ms on a small test DB while a writer holds short commits.
    assert p95 < 300, f"p95={p95:.1f}ms mean={mean:.1f}ms p50={p50:.1f}ms samples={samples}"
    # Expose numbers for the report / pytest -s
    print(
        f"feed_latency_during_writes_ms p50={p50:.1f} p95={p95:.1f} mean={mean:.1f} "
        f"max={max(samples):.1f} n={len(samples)}"
    )
