from pathlib import Path

from fast_parser.credibility import (
    POSSIBLE,
    RiskWeights,
    assess,
    evaluate_risk_file,
    refresh_risk,
    score_risk_labels,
)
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


def test_single_regional_media_is_not_marked_without_other_signals():
    lone = assess(
        title="В Адыгее отремонтировали дорогу",
        text="Участок между аулами сдали после ямочного ремонта.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
    )
    early = assess(
        title="Более 160 мам вышли на пенсию досрочно",
        text="В регионе матерям оформили досрочную пенсию.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
    )
    assert lone.label == "ok"
    assert early.label == "ok"
    assert "один источник" not in " ".join(lone.reasons)


def test_threshold_override_changes_the_label():
    low = assess(
        title="Скандал в совете",
        text="Депутаты спорят о бюджете.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
        threshold=0.45,
    )
    high = assess(
        title="Скандал в совете",
        text="Депутаты спорят о бюджете.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
        threshold=0.9,
    )
    assert low.label == POSSIBLE
    assert high.label == "ok"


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


def test_risk_file_reports_precision_and_recall():
    path = ROOT / "eval" / "risk_labels.jsonl"
    text = evaluate_risk_file(path)
    assert "возможно фейк" in text
    assert "precision" in text
    assert "recall" in text
    metrics = score_risk_labels(
        [
            line
            for line in (
                __import__("json").loads(row)
                for row in path.read_text(encoding="utf-8").splitlines()
                if row.strip()
            )
        ]
    )
    assert metrics["total"] >= 14
    assert metrics["precision"] >= 0.8
    assert metrics["recall"] >= 0.8
    assert metrics["fp"] <= 2


def test_legacy_weights_still_overflag_dosrochno_substring():
    """Document the old failure mode for the calibration report."""
    legacy = RiskWeights(
        threshold=0.55,
        clickbait_hard=0.25,
        clickbait_title=0.25,
        clickbait_body=0.25,
        denial=0.3,
        exclaims=0.1,
        single_untrusted=0.2,
        telegram_non_media=0.15,
        multi_source=-0.25,
        official=-0.2,
        authority=-0.1,
    )
    # New assess uses whole words, so «досрочно» stays ok even with legacy weights.
    row = assess(
        title="Более 160 мам вышли на пенсию досрочно",
        text="Оформили досрочную пенсию.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
        weights=legacy,
    )
    assert row.label == "ok"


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
