from datetime import datetime, timezone
from pathlib import Path

from fast_parser.cli import main
from fast_parser.models import Article, Feed
from fast_parser.rag.ask import ask
from fast_parser.rag.chunk import chunk_text
from fast_parser.rag.export import export_rag
from fast_parser.search_filters import ArticleFilters
from fast_parser.service import open_session
from fast_parser.timeutil import utcnow

from conftest import settings_for

CATALOG = """
sources:
  - id: south
    name: Южный вестник
    type: газета
    site: https://south.example
    status: ok
    region: Республика Адыгея
    region_code: "01"
    federal_district: Южный
    role: media
    rss:
      - url: https://south.example/rss.xml
        check: ok
  - id: north
    name: Северный вестник
    type: газета
    site: https://north.example
    status: ok
    region: Город Москва
    region_code: "77"
    federal_district: Центральный
    role: media
    rss:
      - url: https://north.example/rss.xml
        check: ok
"""


def _seed(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    session = open_session(settings)
    try:
        feeds = {feed.source_id: feed for feed in session.query(Feed).all()}
        now = datetime.now(timezone.utc)
        long_a = "Бюджет республики обсудили на заседании. " * 40
        long_b = "Новая станция метро открылась в центре города. " * 40
        session.add(
            Article(
                source_id="south",
                feed_id=feeds["south"].id,
                guid="a1",
                url="https://south.example/a1",
                canonical_url="https://south.example/a1",
                content_hash="h1",
                title="Бюджет Адыгеи",
                text=long_a,
                published_at=now,
                fetched_at=utcnow(),
                updated_at=utcnow(),
                category="экономика",
                sentiment="negative",
                fake_score=0.7,
                fake_label="possible",
                fulltext_status="ok",
                pipeline_status="processed",
                content_origin="rss",
            )
        )
        session.add(
            Article(
                source_id="north",
                feed_id=feeds["north"].id,
                guid="a2",
                url="https://north.example/a2",
                canonical_url="https://north.example/a2",
                content_hash="h2",
                title="Метро",
                text=long_b,
                published_at=now,
                fetched_at=utcnow(),
                updated_at=utcnow(),
                category="транспорт",
                sentiment="positive",
                fake_score=0.1,
                fake_label="ok",
                fulltext_status="ok",
                pipeline_status="processed",
                content_origin="rss",
            )
        )
        session.commit()
    finally:
        session.close()
    return settings


def test_chunk_text_overlaps():
    text = ("слово " * 300).strip()
    parts = chunk_text(text, size=200, overlap=40)
    assert len(parts) >= 2
    assert all(parts)


def test_export_rag_jsonl_filters_and_incremental(tmp_path):
    settings = _seed(tmp_path)
    out = tmp_path / "chunks.jsonl"
    session = open_session(settings)
    try:
        report = export_rag(
            session,
            out=out,
            filters=ArticleFilters(fake_view="only", limit=10**9),
            incremental=False,
        )
        assert report.articles == 1
        assert report.chunks >= 1
        first_chunks = report.chunks
        lines = out.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == first_chunks
        row = __import__("json").loads(lines[0])
        assert row["source"] == "south"
        assert row["region_code"] == "01"
        assert row["category"] == "экономика"
        assert row["sentiment"] == "negative"
        assert row["fake_score"] == 0.7
        assert row["url"].endswith("/a1")
        assert "embedding" not in row

        again = export_rag(
            session,
            out=out,
            filters=ArticleFilters(limit=10**9),
            incremental=True,
        )
        assert again.skipped_articles == 1
        assert again.articles == 1
        assert again.chunks >= 1
        assert len(out.read_text(encoding="utf-8").strip().splitlines()) == first_chunks + again.chunks
    finally:
        session.close()


def test_export_rag_parquet_and_ask(tmp_path):
    settings = _seed(tmp_path)
    out = tmp_path / "chunks.parquet"
    session = open_session(settings)
    try:
        report = export_rag(session, out=out, filters=ArticleFilters(limit=10**9))
        assert report.chunks >= 2
        assert out.exists()
    finally:
        session.close()

    result = ask(chunks_path=out, question="станция метро открылась")
    assert result.hits
    assert "метро" in result.hits[0].title.casefold() or "метро" in result.hits[0].text.casefold()
    assert result.answer is None


def test_cli_export_rag_and_ask(tmp_path, capsys):
    settings = _seed(tmp_path)
    out = tmp_path / "out.jsonl"
    assert main(["--config", str(settings.config_path), "export-rag", "--out", str(out), "--category", "экономика"]) == 0
    printed = capsys.readouterr().out
    assert "чанков" in printed
    assert out.exists()
    assert main(["ask", "бюджет республики", "--chunks", str(out)]) == 0
    asked = capsys.readouterr().out
    assert "Вопрос:" in asked
