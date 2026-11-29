from datetime import datetime, timezone

from fastapi.testclient import TestClient

from fast_parser.cli import main
from fast_parser.digest import (
    build_digest,
    default_digest_day,
    maybe_run_scheduled_digests,
    parse_digest_targets,
    render_markdown,
)
from fast_parser.models import Feed
from fast_parser.rss.parser import ParsedItem
from fast_parser.schedule_util import get_schedule_state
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


def _seed(settings, day_stamp: datetime):
    session = open_session(settings)
    try:
        feed_a = session.query(Feed).filter(Feed.source_id == "alpha").one()
        feed_b = session.query(Feed).filter(Feed.source_id == "beta").one()
        first = upsert_article(
            session,
            source_id="alpha",
            feed_id=feed_a.id,
            item=_item(
                "https://alpha.example/a1",
                "В Москве открыли метро",
                "В Москве открыли новую станцию метро. Пассажиры уже пользуются ею.",
                published=day_stamp,
            ),
            language="ru",
        )
        second = upsert_article(
            session,
            source_id="beta",
            feed_id=feed_b.id,
            item=_item(
                "https://beta.example/b1",
                "В Москве открыли метро",
                "В Москве открыли новую станцию метро. Пассажиры уже пользуются ею.",
                published=day_stamp,
            ),
            language="ru",
        )
        third = upsert_article(
            session,
            source_id="alpha",
            feed_id=feed_a.id,
            item=_item(
                "https://alpha.example/a2",
                "Слухи без источника",
                "По непроверенным данным в городе что-то случилось.",
                published=day_stamp,
            ),
            language="ru",
        )
        first.article.category = "транспорт"
        first.article.sentiment = "positive"
        first.article.content_hash = "samehash"
        second.article.category = "транспорт"
        second.article.sentiment = "neutral"
        second.article.content_hash = "samehash"
        third.article.category = "происшествия"
        third.article.sentiment = "negative"
        third.article.fake_label = "possible"
        third.article.fake_score = 0.7
        third.article.extra = {"risk": {"reasons": ["слух без источника"]}}
        session.commit()
        return first.article.published_at.date()
    finally:
        session.close()


def test_default_digest_day_before_noon():
    noonish = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)  # 11:00 Moscow
    assert default_digest_day(now=noonish).isoformat() == "2026-11-28"
    afternoon = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)  # 15:00 Moscow
    assert default_digest_day(now=afternoon).isoformat() == "2026-11-29"


def test_build_digest_clusters_and_suspicious(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    day = _seed(settings, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    session = open_session(settings)
    try:
        report = build_digest(session, day=day, region="Город Москва")
    finally:
        session.close()
    assert report.articles == 3
    assert report.clusters
    assert report.clusters[0].source_count >= 2
    assert "метро" in report.clusters[0].title.lower() or "метро" in report.clusters[0].summary.lower()
    assert report.sentiment
    assert report.categories.get("транспорт") == 2
    assert len(report.suspicious) == 1
    assert report.suspicious[0].label == "possible"
    md = render_markdown(report)
    assert "Главные события" in md
    assert "Подозрительные" in md
    assert "возможно фейк" in md


def test_cli_digest_writes_file(tmp_path, capsys):
    settings = settings_for(tmp_path, CATALOG)
    day = _seed(settings, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    out = tmp_path / "out.md"
    code = main(
        [
            "--config",
            str(tmp_path / "settings.yaml"),
            "digest",
            "--date",
            day.isoformat(),
            "--region",
            "Город Москва",
            "--format",
            "md",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert "Сводка за" in text
    assert "метро" in text.lower()
    captured = capsys.readouterr()
    assert "Сводка →" in captured.out


def test_web_digest_and_download(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    day = _seed(settings, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    client = TestClient(create_app(settings))
    page = client.get(f"/digest?date={day.isoformat()}&region=Город%20Москва")
    assert page.status_code == 200
    assert "Ежедневная сводка" in page.text
    assert "метро" in page.text.lower()
    dl = client.get(f"/digest/download?date={day.isoformat()}&format=md")
    assert dl.status_code == 200
    assert "attachment" in dl.headers.get("content-disposition", "")
    assert "Сводка за" in dl.text


def test_parse_targets_and_scheduled_write(tmp_path):
    empty = parse_digest_targets(regions_text="", categories_text="")
    assert len(empty) == 1 and empty[0].region is None and empty[0].category is None
    targets = parse_digest_targets(regions_text="Москва\nСПб", categories_text="экономика")
    assert len(targets) == 2
    assert targets[0].region == "Москва" and targets[0].category == "экономика"

    settings = settings_for(tmp_path, CATALOG)
    day = _seed(settings, datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    session = open_session(settings)
    try:
        state = get_schedule_state(session)
        state.digest_enabled = True
        state.digest_at = "00:00"
        state.digest_regions = "Город Москва"
        state.digest_dir = "digests"
        state.digest_format = "md"
        # Force path: pretend last day is older so maybe_run can write for yesterday.
        state.digest_last_day = None
        session.commit()
    finally:
        session.close()
    # maybe_run uses yesterday Moscow; force=True uses that day too.
    written = maybe_run_scheduled_digests(settings, force=True)
    assert written
    assert written[0].exists()
    assert "Сводка" in written[0].read_text(encoding="utf-8")
