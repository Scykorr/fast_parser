from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from fast_parser.cli import main
from fast_parser.export_xlsx import (
    COLUMNS,
    EXCEL_MAX_CELL_CHARS,
    HEADERS,
    export_xlsx,
)
from fast_parser.models import Feed
from fast_parser.rss.parser import ParsedItem
from fast_parser.search_filters import ArticleFilters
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
    role: media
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
        summary=text[:80],
        text=text,
        authors=["Редакция"],
        published_at=published,
    )


def _seed(settings, *, n: int = 3, long_text: bool = False):
    session = open_session(settings)
    try:
        feed_a = session.query(Feed).filter(Feed.source_id == "alpha").one()
        feed_b = session.query(Feed).filter(Feed.source_id == "beta").one()
        stamp = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
        for index in range(n):
            feed = feed_a if index % 2 == 0 else feed_b
            source_id = "alpha" if index % 2 == 0 else "beta"
            body = ("Ж" * (EXCEL_MAX_CELL_CHARS + 50)) if long_text and index == 0 else f"Текст новости номер {index}. Второе предложение."
            result = upsert_article(
                session,
                source_id=source_id,
                feed_id=feed.id,
                item=_item(
                    f"https://{source_id}.example/n{index}",
                    f"Заголовок {index}",
                    body,
                    published=stamp,
                ),
                language="ru",
            )
            article = result.article
            article.category = "экономика" if index % 2 == 0 else "политика"
            article.sentiment = "positive" if index % 2 == 0 else "negative"
            article.sentiment_score = 0.8 if index % 2 == 0 else 0.2
            if index == 0:
                article.fake_label = "possible"
                article.fake_score = 0.7
            elif index == 1:
                article.fake_label = "review"
                article.fake_score = 0.3
            else:
                article.fake_label = None
                article.fake_score = 0.05
            article.content_origin = "rss"
            article.fulltext_status = "ok"
            article.domain = f"{source_id}.example"
        session.commit()
    finally:
        session.close()


def test_headers_and_pandas_roundtrip(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=5)
    out = tmp_path / "news.xlsx"
    session = open_session(settings)
    try:
        report = export_xlsx(session, out=out, filters=ArticleFilters(limit=10**9))
    finally:
        session.close()
    assert report.rows == 5
    assert out.exists()
    assert HEADERS == [col[0] for col in COLUMNS]

    book = load_workbook(out)
    assert set(book.sheetnames) >= {"Новости", "Сводка", "Словарь полей"}
    news = book["Новости"]
    assert [cell.value for cell in news[1]] == HEADERS
    assert news.freeze_panes == "A2"
    assert news.auto_filter.ref

    # Risk colour on first data row (possible)
    fill = news.cell(2, 1).fill.fgColor
    assert fill is not None

    frame = pd.read_excel(out, sheet_name="Новости")
    assert list(frame.columns) == HEADERS
    assert len(frame) == 5
    assert frame["ID"].dtype.kind in "iu"
    assert "возможно фейк" in set(frame["Уровень риска"].astype(str))
    assert "требует проверки" in set(frame["Уровень риска"].astype(str))
    assert "положительная" in set(frame["Тональность"].astype(str))


def test_filters_region_and_text_truncation(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=4, long_text=True)
    out = tmp_path / "moscow.xlsx"
    session = open_session(settings)
    try:
        report = export_xlsx(
            session,
            out=out,
            filters=ArticleFilters(regions=["Город Москва"], limit=10**9),
        )
    finally:
        session.close()
    frame = pd.read_excel(out, sheet_name="Новости")
    assert report.rows == len(frame)
    assert set(frame["Регион"].dropna().astype(str)) == {"Город Москва"}
    assert report.truncated_cells >= 1
    assert (frame["Текст обрезан"] == "да").any()
    assert frame.loc[frame["Текст обрезан"] == "да", "Текст"].str.len().max() <= EXCEL_MAX_CELL_CHARS


def test_sheet_split_and_also_csv(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=5)
    out = tmp_path / "split.xlsx"
    session = open_session(settings)
    try:
        report = export_xlsx(
            session,
            out=out,
            filters=ArticleFilters(limit=10**9),
            max_rows_per_sheet=2,
            also_csv=True,
            table_row_limit=100,
        )
    finally:
        session.close()
    assert report.rows == 5
    assert report.sheets >= 3
    book = load_workbook(out)
    news_sheets = [name for name in book.sheetnames if name.startswith("Новости")]
    assert len(news_sheets) >= 3
    csv_path = out.with_suffix(".csv")
    assert csv_path.exists()
    raw = csv_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")


def test_cli_and_web_download(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    _seed(settings, n=3)
    out = tmp_path / "cli.xlsx"
    code = main(
        [
            "--config",
            str(tmp_path / "settings.yaml"),
            "export-xlsx",
            "--out",
            str(out),
            "--region",
            "Город Москва",
        ]
    )
    assert code == 0
    assert out.exists()
    frame = pd.read_excel(out, sheet_name="Новости")
    assert len(frame) >= 1

    client = TestClient(create_app(settings))
    form_page = client.get("/export.xlsx?region=Город%20Москва")
    assert form_page.status_code in {200, 303, 307}
    response = client.post(
        "/export/run",
        data={"region": "Город Москва", "format": "xlsx", "include_text": "yes", "sort": "date"},
    )
    assert response.status_code == 200
    assert "spreadsheetml" in response.headers.get("content-type", "")
    saved = tmp_path / "web.xlsx"
    saved.write_bytes(response.content)
    web_frame = pd.read_excel(saved, sheet_name="Новости")
    assert len(web_frame) >= 1
