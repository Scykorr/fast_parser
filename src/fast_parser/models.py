from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class UTCDateTime(TypeDecorator):
    """Store UTC wall time and always read it back as an aware UTC datetime."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class FederalDistrict(Base):
    __tablename__ = "federal_districts"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)


class Region(Base):
    __tablename__ = "regions"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    district_id: Mapped[int | None] = mapped_column(SmallInteger, ForeignKey("federal_districts.id"), index=True)


class CategoryLookup(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    title: Mapped[str] = mapped_column(String(128), unique=True)


class TelegramCursor(Base):
    """Last Telegram message id seen for one catalog channel."""

    __tablename__ = "telegram_cursors"

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), primary_key=True)
    username: Mapped[str] = mapped_column(String(128))
    last_message_id: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class VkCursor(Base):
    """Last VK wall post id seen for one catalog community."""

    __tablename__ = "vk_cursors"

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), primary_key=True)
    screen_name: Mapped[str] = mapped_column(String(128), default="")
    owner_id: Mapped[int | None] = mapped_column(Integer)
    last_post_id: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class HtmlCursor(Base):
    """Checkpoint for HTML-site listing collect (ETag + newest URL)."""

    __tablename__ = "html_cursors"

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), primary_key=True)
    list_url: Mapped[str] = mapped_column(String(2048), default="")
    etag: Mapped[str | None] = mapped_column(String(512))
    last_modified: Mapped[str | None] = mapped_column(String(128))
    newest_url: Mapped[str | None] = mapped_column(String(2048))
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SourceOverride(Base):
    """Manual enable/disable/delete/edit that survives YAML catalog reload."""

    __tablename__ = "source_overrides"

    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    origin: Mapped[str] = mapped_column(String(16), default="catalog")  # catalog | user
    enabled: Mapped[bool | None] = mapped_column(Boolean)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    delete_articles: Mapped[bool] = mapped_column(Boolean, default=False)
    name: Mapped[str | None] = mapped_column(String(255))
    type: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str | None] = mapped_column(String(16))
    region: Mapped[str | None] = mapped_column(String(128))
    region_code: Mapped[str | None] = mapped_column(String(8))
    federal_district: Mapped[str | None] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)
    disabled_reason: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ScheduleState(Base):
    """Singleton row: user schedule, since-date and last/next run status."""

    __tablename__ = "schedule_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    every: Mapped[str] = mapped_column(String(32), default="2h")
    every_seconds: Mapped[int] = mapped_column(Integer, default=7200)
    since_date: Mapped[str | None] = mapped_column(String(10))
    last_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    next_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_status: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(Text)
    export_rag: Mapped[bool] = mapped_column(Boolean, default=False)
    export_rag_path: Mapped[str] = mapped_column(String(512), default="data/rag/chunks.jsonl")
    running: Mapped[bool] = mapped_column(Boolean, default=False)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    digest_at: Mapped[str] = mapped_column(String(8), default="07:00")
    digest_regions: Mapped[str | None] = mapped_column(Text)
    digest_categories: Mapped[str | None] = mapped_column(Text)
    digest_format: Mapped[str] = mapped_column(String(8), default="md")
    digest_dir: Mapped[str] = mapped_column(String(512), default="data/digests")
    digest_last_day: Mapped[str | None] = mapped_column(String(10))


class SavedSearch(Base):
    __tablename__ = "saved_searches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    query_json: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    nid: Mapped[int | None] = mapped_column(Integer, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    type: Mapped[str] = mapped_column(String(64))
    role: Mapped[str | None] = mapped_column(String(16), index=True)
    site: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(String(128))
    region_code: Mapped[str | None] = mapped_column(String(8), index=True)
    federal_district: Mapped[str | None] = mapped_column(String(64), index=True)
    telegram_username: Mapped[str | None] = mapped_column(String(128))
    telegram_title: Mapped[str | None] = mapped_column(String(255))
    telegram_check: Mapped[str | None] = mapped_column(String(32))
    telegram_meta: Mapped[dict | None] = mapped_column(JSON)
    vk_screen_name: Mapped[str | None] = mapped_column(String(128))
    vk_group_id: Mapped[int | None] = mapped_column(Integer)
    vk_title: Mapped[str | None] = mapped_column(String(255))
    vk_check: Mapped[str | None] = mapped_column(String(32))
    vk_meta: Mapped[dict | None] = mapped_column(JSON)
    html_list_url: Mapped[str | None] = mapped_column(String(2048))
    html_check: Mapped[str | None] = mapped_column(String(32))
    html_meta: Mapped[dict | None] = mapped_column(JSON)
    managed_by: Mapped[str | None] = mapped_column(String(16), default="catalog")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)

    feeds: Mapped[list["Feed"]] = relationship(back_populates="source")
    articles: Mapped[list["Article"]] = relationship(back_populates="source")


class Feed(Base):
    __tablename__ = "feeds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), index=True)
    url: Mapped[str] = mapped_column(String(1024), unique=True)
    title: Mapped[str | None] = mapped_column(String(512))
    fulltext_hint: Mapped[str | None] = mapped_column(String(64))
    check_status: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    http_code: Mapped[int | None] = mapped_column(Integer)
    meta: Mapped[dict | None] = mapped_column(JSON)

    source: Mapped["Source"] = relationship(back_populates="feeds")
    state: Mapped["FeedState | None"] = relationship(back_populates="feed", uselist=False)
    articles: Mapped[list["Article"]] = relationship(back_populates="feed")
    fetch_logs: Mapped[list["FetchLog"]] = relationship(back_populates="feed")


class FeedState(Base):
    """Per-feed catch-up cursor: validators for conditional GET and the newest item seen."""

    __tablename__ = "feed_states"

    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id"), primary_key=True)
    etag: Mapped[str | None] = mapped_column(String(512))
    last_modified: Mapped[str | None] = mapped_column(String(128))
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_status: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_http_status: Mapped[int | None] = mapped_column(Integer)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    newest_published_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    newest_guid: Mapped[str | None] = mapped_column(String(1024))
    newest_url: Mapped[str | None] = mapped_column(String(2048))
    items_seen: Mapped[int] = mapped_column(Integer, default=0)

    feed: Mapped["Feed"] = relationship(back_populates="state")


class FetchLog(Base):
    __tablename__ = "fetch_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("feeds.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    items_fetched: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    items_updated: Mapped[int] = mapped_column(Integer, default=0)

    feed: Mapped["Feed"] = relationship(back_populates="fetch_logs")


class Article(Base):
    """Stored article. Derived NLP columns stay null until a later stage fills them."""

    __tablename__ = "articles"
    __table_args__ = (
        UniqueConstraint("canonical_url", name="uq_articles_canonical_url"),
        UniqueConstraint("source_id", "content_hash", name="uq_articles_source_content"),
        Index("ix_articles_feed_guid", "feed_id", "guid"),
        Index("ix_articles_published_at", "published_at"),
        Index("ix_articles_event_id", "event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"), index=True)
    source_nid: Mapped[int | None] = mapped_column(Integer, index=True)
    region_id: Mapped[int | None] = mapped_column(SmallInteger, index=True)
    district_id: Mapped[int | None] = mapped_column(SmallInteger, index=True)
    category_id: Mapped[int | None] = mapped_column(SmallInteger, index=True)
    feed_id: Mapped[int | None] = mapped_column(ForeignKey("feeds.id"), index=True)
    guid: Mapped[str | None] = mapped_column(String(1024))
    url: Mapped[str] = mapped_column(String(2048))
    canonical_url: Mapped[str] = mapped_column(String(2048))
    content_hash: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, default="")
    authors: Mapped[list | None] = mapped_column(JSON)
    language: Mapped[str | None] = mapped_column(String(16), default="ru", index=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    category: Mapped[str | None] = mapped_column(String(128), index=True)
    category_confidence: Mapped[float | None] = mapped_column(Float)
    sentiment: Mapped[str | None] = mapped_column(String(16), index=True)
    sentiment_score: Mapped[float | None] = mapped_column(Float)
    fake_score: Mapped[float | None] = mapped_column(Float)
    fake_label: Mapped[str | None] = mapped_column(String(64), index=True)
    event_id: Mapped[str | None] = mapped_column(String(32))
    content_origin: Mapped[str] = mapped_column(String(32), default="rss", index=True)
    fulltext_status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    fulltext_attempts: Mapped[int] = mapped_column(Integer, default=0)
    fulltext_error: Mapped[str | None] = mapped_column(Text)
    fulltext_next_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pipeline_status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    text_length: Mapped[int | None] = mapped_column(Integer)
    tags: Mapped[list | None] = mapped_column(JSON)
    extra: Mapped[dict | None] = mapped_column(JSON)
    # Empty until a future pgvector migration. Kept so exports and copies have a slot.
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)

    source: Mapped["Source"] = relationship(back_populates="articles")
    feed: Mapped["Feed | None"] = relationship(back_populates="articles")

    def to_export_dict(
        self,
        source_name: str | None = None,
        *,
        region: str | None = None,
        region_code: str | None = None,
        federal_district: str | None = None,
    ) -> dict:
        """Clean text plus the metadata a later RAG export will send as-is."""
        published = self.published_at.isoformat() if self.published_at else None
        return {
            "source": self.source_id,
            "source_name": source_name,
            "region": region,
            "region_code": region_code,
            "federal_district": federal_district,
            "url": self.canonical_url,
            "published_at": published,
            "authors": list(self.authors or []),
            "title": self.title,
            "text": self.text,
            "category": self.category,
            "sentiment": self.sentiment,
            "fake_score": self.fake_score,
        }


class DomainBreaker(Base):
    """A domain that stopped answering is paused so it does not hold the run."""

    __tablename__ = "domain_breakers"

    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    open_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
