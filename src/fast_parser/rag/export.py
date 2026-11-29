"""Export filtered articles as RAG chunks (JSONL or Parquet)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from fast_parser.models import Article, Source
from fast_parser.rag.chunk import DEFAULT_OVERLAP, DEFAULT_SIZE, chunk_text
from fast_parser.search_filters import ArticleFilters, apply_article_filters


@dataclass
class ExportReport:
    articles: int = 0
    chunks: int = 0
    skipped_articles: int = 0
    path: Path | None = None
    state_path: Path | None = None
    seconds: float = 0.0
    bytes: int = 0
    with_embeddings: bool = False

    def summary(self) -> str:
        size = f"{self.bytes / 1024:.1f} КиБ" if self.bytes < 1024 * 1024 else f"{self.bytes / (1024 * 1024):.2f} МиБ"
        return (
            f"Экспорт RAG\n"
            f"  статей {self.articles}, чанков {self.chunks}, "
            f"пропущено уже выгруженных {self.skipped_articles}\n"
            f"  файл {self.path} ({size}), {self.seconds:.1f} с"
            + (", с эмбеддингами" if self.with_embeddings else "")
        )


@dataclass
class _State:
    article_ids: set[int] = field(default_factory=set)

    @classmethod
    def load(cls, path: Path) -> "_State":
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        ids = {int(item) for item in raw.get("article_ids", [])}
        return cls(article_ids=ids)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"article_ids": sorted(self.article_ids)}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export_rag(
    session: Session,
    *,
    out: Path,
    filters: ArticleFilters | None = None,
    incremental: bool = False,
    chunk_size: int = DEFAULT_SIZE,
    chunk_overlap: int = DEFAULT_OVERLAP,
    embeddings: bool = False,
    embed_model: str = "cointegrated/rubert-tiny2",
    state_path: Path | None = None,
) -> ExportReport:
    """Write chunks for articles that match the same filters as the feed.

    Incremental mode appends only articles whose ids are not yet listed in
    the sidecar state file. Full texts shorter than a few characters are
    skipped. Optional embeddings need the ``ml`` extra and stay local.
    """
    started = time.monotonic()
    out = Path(out)
    fmt = _format_of(out)
    state_file = state_path or Path(str(out) + ".state.json")
    # Full export rewrites the file and resets the sidecar; incremental
    # skips article ids already listed there after a previous run.
    state = _State.load(state_file) if incremental else _State()
    known = set(state.article_ids) if incremental else set()

    encoder = _encoder(embed_model) if embeddings else None
    rows = _iter_articles(session, filters)
    chunks: list[dict] = []
    articles = 0
    skipped = 0
    for article, source in rows:
        if article.id in known:
            skipped += 1
            continue
        body = (article.text or "").strip()
        if len(body) < 40:
            continue
        pieces = chunk_text(body, size=chunk_size, overlap=chunk_overlap)
        if not pieces:
            continue
        articles += 1
        vectors = encoder.embed(pieces) if encoder is not None else None
        for index, piece in enumerate(pieces):
            row = _chunk_row(article, source, index=index, text=piece)
            if vectors is not None:
                row["embedding"] = [float(v) for v in vectors[index]]
            chunks.append(row)
        state.article_ids.add(int(article.id))

    out.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "jsonl":
        _write_jsonl(out, chunks, append=incremental and out.exists())
    else:
        _write_parquet(out, chunks, merge_existing=incremental and out.exists())

    state.save(state_file)

    return ExportReport(
        articles=articles,
        chunks=len(chunks),
        skipped_articles=skipped,
        path=out,
        state_path=state_file,
        seconds=time.monotonic() - started,
        bytes=out.stat().st_size if out.exists() else 0,
        with_embeddings=encoder is not None,
    )


def _iter_articles(session: Session, filters: ArticleFilters | None):
    stmt = select(Article, Source).join(Source, Article.source_id == Source.id)
    if filters is not None:
        # Export ignores page size: every match becomes chunks.
        filters.limit = 10**9
        filters.offset = 0
        stmt = apply_article_filters(session, stmt, filters)
    stmt = stmt.order_by(Article.id)
    return session.execute(stmt).all()


def _chunk_row(article: Article, source: Source, *, index: int, text: str) -> dict:
    published = article.published_at.isoformat() if article.published_at else None
    return {
        "chunk_id": f"{article.id}:{index}",
        "article_id": int(article.id),
        "chunk_index": index,
        "text": text,
        "title": article.title or "",
        "source": article.source_id,
        "source_name": source.name,
        "region": source.region,
        "region_code": source.region_code,
        "published_at": published,
        "category": article.category,
        "sentiment": article.sentiment,
        "fake_score": article.fake_score,
        "fake_label": article.fake_label,
        "url": article.canonical_url,
        "event_id": article.event_id,
    }


def _format_of(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        return "jsonl"
    if suffix in {".parquet", ".pq"}:
        return "parquet"
    raise ValueError("Файл экспорта должен заканчиваться на .jsonl или .parquet")


def _write_jsonl(path: Path, rows: list[dict], *, append: bool) -> None:
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _write_parquet(path: Path, rows: list[dict], *, merge_existing: bool) -> None:
    import duckdb

    connection = duckdb.connect()
    try:
        connection.execute(
            """
            CREATE TABLE chunks (
                chunk_id VARCHAR, article_id BIGINT, chunk_index INTEGER,
                text VARCHAR, title VARCHAR, source VARCHAR, source_name VARCHAR,
                region VARCHAR, region_code VARCHAR, published_at VARCHAR,
                category VARCHAR, sentiment VARCHAR, fake_score DOUBLE,
                fake_label VARCHAR, url VARCHAR, event_id VARCHAR, embedding DOUBLE[]
            )
            """
        )
        if merge_existing and path.exists():
            # Older parquet files may lack event_id — fill NULL.
            cols = connection.execute(f"DESCRIBE SELECT * FROM read_parquet('{path.as_posix()}')").fetchall()
            names = {row[0] for row in cols}
            event_expr = "event_id" if "event_id" in names else "NULL"
            connection.execute(
                "INSERT INTO chunks SELECT chunk_id, article_id, chunk_index, text, title, "
                "source, source_name, region, region_code, published_at, category, sentiment, "
                f"fake_score, fake_label, url, {event_expr}, "
                "CASE WHEN typeof(embedding)='DOUBLE[]' THEN embedding ELSE NULL END "
                f"FROM read_parquet('{path.as_posix()}')"
            )
        if rows:
            connection.executemany(
                "INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        row["chunk_id"],
                        row["article_id"],
                        row["chunk_index"],
                        row["text"],
                        row["title"],
                        row["source"],
                        row["source_name"],
                        row["region"],
                        row["region_code"],
                        row["published_at"],
                        row["category"],
                        row["sentiment"],
                        row["fake_score"],
                        row["fake_label"],
                        row["url"],
                        row.get("event_id"),
                        row.get("embedding"),
                    )
                    for row in rows
                ],
            )
        connection.execute(f"COPY chunks TO '{path.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        connection.close()


def _encoder(model_name: str):
    from fast_parser.pipeline.ml_models import category_encoder, ml_available

    if not ml_available():
        raise RuntimeError(
            "Эмбеддинги требуют extra ml: pip install -e \".[ml]\" "
            "(на Windows — CPU-сборка torch из раздела Установка)"
        )
    return category_encoder(model_name)
