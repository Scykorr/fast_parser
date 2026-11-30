from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from fast_parser.models import Base


# SQLite waits this long (ms) when another connection holds a write lock.
_SQLITE_BUSY_TIMEOUT_MS = 15_000


def make_engine(url: str) -> Engine:
    """Build an engine tuned for concurrent web reads during background collect.

    SQLite: WAL so readers do not wait for writers; busy_timeout for short lock waits.
    PostgreSQL: dedicated QueuePool (separate from HTTP client pools).
    """
    connect_args: dict = {}
    kwargs: dict = {"future": True}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = _SQLITE_BUSY_TIMEOUT_MS / 1000.0
        _ensure_sqlite_parent(url)
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
    elif url.startswith("postgresql"):
        # Own pool for app/DB sessions; web requests and collect share the engine.
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 10
        kwargs["pool_pre_ping"] = True
        kwargs["pool_recycle"] = 1800
    engine = create_engine(url, connect_args=connect_args, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_on_connect(dbapi_conn, _connection_record) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            # WAL: concurrent readers during collect writes. Skip for :memory:.
            if ":memory:" not in (url or ""):
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()
            dbapi_conn.create_function(
                "py_lower",
                1,
                lambda value: value.casefold() if isinstance(value, str) else value,
            )

    return engine


# Nullable columns added after the first SQLite file may already exist.
# create_all does not alter an existing table.
_SOURCE_COLUMN_UPGRADES = (
    ("region", "VARCHAR(128)"),
    ("region_code", "VARCHAR(8)"),
    ("federal_district", "VARCHAR(64)"),
    ("nid", "INTEGER"),
    ("role", "VARCHAR(16)"),
    ("vk_screen_name", "VARCHAR(128)"),
    ("vk_group_id", "INTEGER"),
    ("vk_title", "VARCHAR(255)"),
    ("vk_check", "VARCHAR(32)"),
    ("vk_meta", "JSON"),
    ("html_list_url", "VARCHAR(2048)"),
    ("html_check", "VARCHAR(32)"),
    ("html_meta", "JSON"),
    ("managed_by", "VARCHAR(16)"),
)
_ARTICLE_COLUMN_UPGRADES = (
    ("source_nid", "INTEGER"),
    ("region_id", "INTEGER"),
    ("district_id", "INTEGER"),
    ("category_id", "INTEGER"),
    ("embedding", "BLOB"),
    ("category_confidence", "FLOAT"),
    ("fake_label", "VARCHAR(64)"),
    ("domain", "VARCHAR(255)"),
    ("text_length", "INTEGER"),
    ("tags", "JSON"),
    ("fulltext_status", "VARCHAR(16) DEFAULT 'pending'"),
    ("fulltext_attempts", "INTEGER DEFAULT 0"),
    ("fulltext_error", "TEXT"),
    ("fulltext_next_at", "TIMESTAMP"),
    ("event_id", "VARCHAR(32)"),
)
_SCHEDULE_COLUMN_UPGRADES = (
    ("digest_enabled", "BOOLEAN DEFAULT 0"),
    ("digest_at", "VARCHAR(8) DEFAULT '07:00'"),
    ("digest_regions", "TEXT"),
    ("digest_categories", "TEXT"),
    ("digest_format", "VARCHAR(8) DEFAULT 'md'"),
    ("digest_dir", "VARCHAR(512) DEFAULT 'data/digests'"),
    ("digest_last_day", "VARCHAR(10)"),
)


def init_db(url: str) -> sessionmaker[Session]:
    engine = make_engine(url)
    if engine.dialect.name == "postgresql":
        from fast_parser.pg_schema import ensure_postgres

        ensure_postgres(engine)
    else:
        Base.metadata.create_all(engine)
        _upgrade_schema(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _upgrade_schema(engine: Engine) -> None:
    inspector = inspect(engine)
    if "sources" not in inspector.get_table_names():
        return
    present = {column["name"] for column in inspector.get_columns("sources")}
    with engine.begin() as conn:
        for name, ddl in _SOURCE_COLUMN_UPGRADES:
            if name not in present:
                conn.execute(text(f"ALTER TABLE sources ADD COLUMN {name} {ddl}"))
        if "articles" in inspector.get_table_names():
            article_cols = {column["name"] for column in inspector.get_columns("articles")}
            added_article = False
            for name, ddl in _ARTICLE_COLUMN_UPGRADES:
                if name not in article_cols:
                    conn.execute(text(f"ALTER TABLE articles ADD COLUMN {name} {ddl}"))
                    added_article = True
            if "fulltext_status" not in article_cols or added_article:
                conn.execute(
                    text(
                        """
                        UPDATE articles
                        SET fulltext_status = 'ok'
                        WHERE (fulltext_status IS NULL OR fulltext_status = 'pending')
                          AND (
                            content_origin IN ('extracted', 'telegram', 'vk')
                            OR length(text) >= 500
                          )
                        """
                    )
                )
            if added_article:
                conn.execute(
                    text(
                        """
                        UPDATE articles
                        SET text_length = length(text)
                        WHERE text_length IS NULL
                        """
                    )
                )
                conn.execute(
                    text(
                        """
                        UPDATE articles
                        SET category_confidence = json_extract(extra, '$.category_confidence')
                        WHERE category_confidence IS NULL
                          AND json_extract(extra, '$.category_confidence') IS NOT NULL
                        """
                    )
                )
                conn.execute(
                    text(
                        """
                        UPDATE articles
                        SET tags = json_extract(extra, '$.categories')
                        WHERE tags IS NULL
                          AND json_type(extra, '$.categories') = 'array'
                        """
                    )
                )
        if "schedule_state" in inspector.get_table_names():
            schedule_cols = {column["name"] for column in inspector.get_columns("schedule_state")}
            for name, ddl in _SCHEDULE_COLUMN_UPGRADES:
                if name not in schedule_cols:
                    conn.execute(text(f"ALTER TABLE schedule_state ADD COLUMN {name} {ddl}"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sources_region_code ON sources (region_code)"))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sources_federal_district "
                "ON sources (federal_district)"
            )
        )
        # Filter / feed indexes (create_all skips indexes on already-existing tables).
        for statement in _SQLITE_FILTER_INDEXES:
            conn.execute(text(statement))


_SQLITE_FILTER_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_articles_published_at ON articles (published_at)",
    "CREATE INDEX IF NOT EXISTS ix_articles_fetched_at ON articles (fetched_at)",
    "CREATE INDEX IF NOT EXISTS ix_articles_source_id ON articles (source_id)",
    "CREATE INDEX IF NOT EXISTS ix_articles_source_nid ON articles (source_nid)",
    "CREATE INDEX IF NOT EXISTS ix_articles_region_id ON articles (region_id)",
    "CREATE INDEX IF NOT EXISTS ix_articles_district_id ON articles (district_id)",
    "CREATE INDEX IF NOT EXISTS ix_articles_category_id ON articles (category_id)",
    "CREATE INDEX IF NOT EXISTS ix_articles_category ON articles (category)",
    "CREATE INDEX IF NOT EXISTS ix_articles_sentiment ON articles (sentiment)",
    "CREATE INDEX IF NOT EXISTS ix_articles_fake_label ON articles (fake_label)",
    "CREATE INDEX IF NOT EXISTS ix_articles_event_id ON articles (event_id)",
    "CREATE INDEX IF NOT EXISTS ix_articles_fulltext_status ON articles (fulltext_status)",
    "CREATE INDEX IF NOT EXISTS ix_articles_pipeline_status ON articles (pipeline_status)",
    "CREATE INDEX IF NOT EXISTS ix_articles_domain ON articles (domain)",
    "CREATE INDEX IF NOT EXISTS ix_articles_language ON articles (language)",
    "CREATE INDEX IF NOT EXISTS ix_articles_content_origin ON articles (content_origin)",
)


def _ensure_sqlite_parent(url: str) -> None:
    if ":memory:" in url:
        return
    marker = "sqlite:///"
    if marker not in url:
        return
    raw = url.split(marker, 1)[1]
    if not raw or raw == ":memory:":
        return
    path = Path(raw)
    if path.parent and str(path.parent) not in {"", "."}:
        path.parent.mkdir(parents=True, exist_ok=True)
