from pathlib import Path

from fast_parser.credibility import POSSIBLE, assess, evaluate_risk_file, refresh_risk
from fast_parser.models import Article, Source
from fast_parser.timeutil import utcnow

from conftest import ROOT


def test_clickbait_from_one_channel_is_marked_and_official_cluster_is_not():
    risky = assess(
        title="СРОЧНО",
        text="Шок: вы не поверите!!!",
        source_count=1,
        official=False,
        role=None,
        origin="telegram",
    )
    calm = assess(
        title="Ставка",
        text="Совет директоров сохранил ставку.",
        source_count=4,
        official=True,
        role="media",
        origin="rss",
    )
    assert risky.label == POSSIBLE
    assert "кликбейт" in " ".join(risky.reasons)
    assert calm.label == "ok"
    assert calm.score < risky.score


def test_refresh_keeps_the_row_and_records_the_reason(session, source_feed):
    db, feed = source_feed
    now = utcnow()
    db.add(
        Article(
            source_id="alpha",
            feed_id=feed.id,
            url="https://alpha.example/1",
            canonical_url="https://alpha.example/1",
            content_hash="h1",
            title="СРОЧНО шок",
            text="Вы не поверите!!!",
            published_at=now,
            fetched_at=now,
            updated_at=now,
            content_origin="telegram",
        )
    )
    db.commit()
    assert refresh_risk(db) == 1
    stored = db.query(Article).one()
    assert stored.fake_label == POSSIBLE
    assert stored.url == "https://alpha.example/1"
    assert stored.extra["risk"]["reasons"]
    source = db.get(Source, "alpha")
    assert source is not None


def test_risk_file_reports_accuracy():
    text = evaluate_risk_file(ROOT / "eval" / "risk_labels.jsonl")
    assert "8" in text
    assert "возможно фейк" in text
    assert "совпало" in text


def test_possible_story_stays_visible_until_the_filter_asks(tmp_path):
    from fast_parser.db import init_db
    from fast_parser.models import Article

    from test_web import _client

    client = _client(tmp_path)
    factory = init_db(f"sqlite:///{(tmp_path / 'parser.sqlite').as_posix()}")
    session = factory()
    marked = session.query(Article).filter(Article.title == "Бюджет Адыгеи").one()
    marked.fake_label = "possible"
    marked.fake_score = 0.8
    session.commit()
    session.close()
    default = client.get("/")
    assert "Бюджет Адыгеи" in default.text
    assert "возможно фейк" in default.text
    assert "risk-possible" in default.text
    hidden = client.get("/", params={"fake_view": "hide"})
    assert "Бюджет Адыгеи" not in hidden.text
    assert "Метро" in hidden.text
    only = client.get("/", params={"fake_view": "only"})
    assert "Бюджет Адыгеи" in only.text
    assert "Метро" not in only.text
    assert client.get("/api/articles").json()["total"] == 2
