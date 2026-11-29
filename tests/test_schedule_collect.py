from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from fast_parser.cli import main
from fast_parser.collect_run import collect
from fast_parser.lockfile import CollectLock
from fast_parser.models import Article, FeedState
from fast_parser.schedule_util import parse_every, parse_since, resolve_since
from fast_parser.service import collect_enabled, open_session, run_once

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
    rss:
      - url: https://alpha.example/rss.xml
        check: ok
"""


def _rss(items: str) -> bytes:
    return f"""<?xml version="1.0"?><rss version="2.0"><channel><title>A</title>
    {items}</channel></rss>""".encode()


def _item(guid: str, day: str, title: str) -> str:
    return f"""<item><title>{title}</title><link>https://alpha.example/{guid}</link>
    <guid>{guid}</guid><pubDate>{day}</pubDate>
    <description>{"Текст новости. " * 40}</description></item>"""


def test_parse_every_and_since():
    assert parse_every("30m") == ("30m", 1800)
    assert parse_every("2h") == ("2h", 7200)
    assert parse_every("1d")[1] == 86400
    assert parse_every(90)[1] == 90
    with pytest.raises(ValueError):
        parse_every("nope")
    assert parse_since("2026-01-15").isoformat() == "2026-01-15"


def test_empty_db_requires_since(tmp_path):
    settings = settings_for(tmp_path, CATALOG)
    session = open_session(settings)
    try:
        with pytest.raises(ValueError, match="since"):
            resolve_since(session=session, settings=settings, since_arg=None, interactive=False)
        day = resolve_since(session=session, settings=settings, since_arg="2026-11-01", interactive=False)
        assert day.isoformat() == "2026-11-01"
    finally:
        session.close()


def test_since_filters_old_items(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=False)
    body = _rss(
        _item("1", "Sat, 01 Nov 2026 12:00:00 +0000", "Старая")
        + _item("2", "Sat, 20 Nov 2026 12:00:00 +0000", "Новая")
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    transport = httpx.MockTransport(handler)
    session = open_session(settings)
    try:
        import asyncio

        async def _run():
            async with httpx.AsyncClient(transport=transport) as client:
                return await collect_enabled(
                    settings,
                    session,
                    client=client,
                    since=datetime(2026, 11, 10, tzinfo=UTC),
                )

        stats = asyncio.run(_run())
        assert stats.items_new == 1
        assert stats.items_skipped_before_since == 1
        titles = {a.title for a in session.query(Article).all()}
        assert titles == {"Новая"}
    finally:
        session.close()


def test_checkpoint_skips_already_seen(tmp_path):
    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=False)
    body = _rss(_item("1", "Sat, 20 Nov 2026 12:00:00 +0000", "Одна"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"ETag": "v1"})

    transport = httpx.MockTransport(handler)
    session = open_session(settings)
    try:
        import asyncio

        async def _run():
            async with httpx.AsyncClient(transport=transport) as client:
                return await collect_enabled(settings, session, client=client)

        first = asyncio.run(_run())
        assert first.items_new == 1
        second = asyncio.run(_run())
        # Second pass: either not_modified or checkpoint duplicates, not new rows.
        assert second.items_new == 0
        assert session.query(Article).count() == 1
        state = session.query(FeedState).one()
        assert state.newest_published_at is not None
    finally:
        session.close()


def test_collect_lock_blocks_overlap(tmp_path):
    lock_file = tmp_path / "collect.lock"
    first = CollectLock(lock_file)
    assert first.acquire()
    second = CollectLock(lock_file)
    assert second.acquire() is False
    first.release()
    assert second.acquire()
    second.release()


def test_cli_collect_since_on_empty(tmp_path, capsys):
    settings_for(tmp_path, "sources: []\n")
    # Empty catalog: since not required.
    assert main(["--config", str(tmp_path / "settings.yaml"), "collect"]) == 0
    assert "Прогон завершён" in capsys.readouterr().out

    settings = settings_for(tmp_path, CATALOG, fetch_fulltext=False)
    code = main(["--config", str(settings.config_path), "collect"])
    assert code == 2
    assert "since" in capsys.readouterr().err.casefold()


def test_schedule_once_uses_interval(tmp_path, monkeypatch):
    settings = settings_for(tmp_path, "sources: []\n")
    called = {}

    def fake_collect(settings, **kwargs):
        from fast_parser.collect_run import CollectReport
        from fast_parser.service import RunStats

        called["ok"] = True
        return CollectReport(stats=RunStats())

    monkeypatch.setattr("fast_parser.collect_run.collect", fake_collect)
    from fast_parser.collect_run import run_schedule_loop

    assert run_schedule_loop(settings, every="30m", once=True) == 0
    assert called["ok"]
