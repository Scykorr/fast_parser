from pathlib import Path

from fast_parser.credibility import (
    POSSIBLE,
    REVIEW,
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


def test_rumor_and_anonymous_telegram_cluster_raise_levels():
    rumor = assess(
        title="По непроверенным данным закрывают аэропорт",
        text="Близкий к администрации источник сообщил о полной остановке рейсов.",
        source_count=1,
        official=False,
        role="media",
        origin="rss",
    )
    cluster = assess(
        title="Анонимный вброс",
        text="По данным источников в штабе завтра объявят чрезвычайное положение!!!",
        source_count=1,
        official=False,
        role="public",
        origin="telegram",
        telegram_untrusted_count=3,
    )
    assert rumor.label == REVIEW
    assert "без ссылки" in " ".join(rumor.reasons)
    assert cluster.label == POSSIBLE
    assert any("public" in reason or "аноним" in reason for reason in cluster.reasons)


def test_refresh_counts_only_public_role_in_anonymous_cluster(session, source_feed):
    db, _feed = source_feed
    now = utcnow()
    for sid, role in (("pub_a", "public"), ("pub_b", "public"), ("pub_c", "public")):
        db.merge(
            Source(
                id=sid,
                name=sid,
                type="test",
                role=role,
                site=f"https://t.me/{sid}",
                status="ok",
                updated_at=now,
            )
        )
    shared = "Один и тот же текст про закрытие границы на сутки без ссылок."
    for sid in ("pub_a", "pub_b", "pub_c"):
        db.add(
            Article(
                source_id=sid,
                feed_id=None,
                url=f"https://t.me/{sid}/1",
                canonical_url=f"https://t.me/{sid}/1",
                content_hash="same-cluster",
                title="Закрытие границы",
                text=shared,
                published_at=now,
                fetched_at=now,
                updated_at=now,
                content_origin="telegram",
            )
        )
    db.commit()
    assert refresh_risk(db) == 3
    reasons = " ".join(db.query(Article).filter_by(source_id="pub_a").one().extra["risk"]["reasons"])
    assert "аноним" in reasons or "public" in reasons
    assert db.query(Article).filter_by(source_id="pub_a").one().fake_label in {POSSIBLE, REVIEW}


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
        threshold_review=0.8,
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


def test_risk_file_meets_recall_and_high_precision_goals():
    path = ROOT / "eval" / "risk_labels.jsonl"
    text = evaluate_risk_file(path)
    assert "требует проверки" in text or "review" in text.lower() or "precision" in text
    rows = [
        __import__("json").loads(row)
        for row in path.read_text(encoding="utf-8").splitlines()
        if row.strip()
    ]
    metrics = score_risk_labels(rows)
    assert metrics["total"] >= 20
    assert metrics["review_recall"] >= 0.95
    assert metrics["high_precision"] >= 0.95
    assert metrics["fp"] == 0


def test_possible_and_review_stay_visible_until_the_filter_asks(tmp_path):
    from fast_parser.db import init_db
    from fast_parser.models import Article

    from test_web import _client

    client = _client(tmp_path)
    factory = init_db(f"sqlite:///{(tmp_path / 'parser.sqlite').as_posix()}")
    session = factory()
    marked = session.query(Article).filter(Article.title == "Бюджет Адыгеи").one()
    marked.fake_label = "possible"
    marked.fake_score = 0.8
    other = session.query(Article).filter(Article.title == "Метро").one()
    other.fake_label = "review"
    other.fake_score = 0.3
    session.commit()
    session.close()
    default = client.get("/")
    assert "Бюджет Адыгеи" in default.text
    assert "Метро" in default.text
    assert "возможно фейк" in default.text
    assert "требует проверки" in default.text
    hidden = client.get("/", params={"fake_view": "hide"})
    assert "Бюджет Адыгеи" not in hidden.text
    assert "Метро" not in hidden.text
    only = client.get("/", params={"fake_view": "only"})
    assert "Бюджет Адыгеи" in only.text
    assert "Метро" not in only.text
    review = client.get("/", params={"fake_view": "review"})
    assert "Метро" in review.text
    assert "Бюджет Адыгеи" not in review.text
    by_risk = client.get("/", params={"sort": "risk"})
    assert by_risk.status_code == 200
    page = client.get("/suspicious")
    assert page.status_code == 200
    assert "Подозрительные" in page.text
    assert "Бюджет Адыгеи" in page.text
    assert client.get("/api/suspicious").json()["levels"]["possible"] >= 1
