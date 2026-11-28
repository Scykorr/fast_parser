"""Answer a question from exported chunks. Ollama is optional and off by default."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from urllib import error, request

_TOKEN = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+", re.UNICODE)


@dataclass
class AskHit:
    chunk_id: str
    score: float
    title: str
    source_name: str
    url: str
    text: str
    published_at: str | None


@dataclass
class AskResult:
    question: str
    hits: list[AskHit]
    answer: str | None = None
    mode: str = "lexical"

    def summary(self) -> str:
        lines = [f"Вопрос: {self.question}", f"Поиск: {self.mode}, найдено {len(self.hits)}"]
        for index, hit in enumerate(self.hits, start=1):
            stamp = hit.published_at or "—"
            lines.append(
                f"{index}. [{hit.score:.3f}] {hit.source_name} · {stamp}\n"
                f"   {hit.title}\n"
                f"   {hit.text[:280]}{'…' if len(hit.text) > 280 else ''}\n"
                f"   {hit.url}"
            )
        if self.answer:
            lines.append("Ответ Ollama:")
            lines.append(self.answer)
        return "\n".join(lines)


def ask(
    *,
    chunks_path: Path,
    question: str,
    top_k: int = 5,
    ollama: bool = False,
    ollama_url: str = "http://127.0.0.1:11434",
    ollama_model: str = "qwen3:8b",
    embed_model: str = "cointegrated/rubert-tiny2",
) -> AskResult:
    """Search local chunks. Embeddings are used when present and ml is installed.

    ``ollama`` stays false unless the caller turns it on. Nothing is sent to a
    cloud service: only the local Ollama endpoint is contacted.
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("Пустой вопрос")
    rows = list(_load_chunks(chunks_path))
    if not rows:
        return AskResult(question=question, hits=[], mode="empty")

    mode = "lexical"
    if any(isinstance(row.get("embedding"), list) and row["embedding"] for row in rows):
        try:
            hits = _vector_hits(rows, question, top_k=top_k, model_name=embed_model)
            mode = "embedding"
        except Exception:
            hits = _lexical_hits(rows, question, top_k=top_k)
            mode = "lexical"
    else:
        hits = _lexical_hits(rows, question, top_k=top_k)

    answer = None
    if ollama and hits:
        answer = _ollama_answer(
            question=question,
            hits=hits,
            base_url=ollama_url.rstrip("/"),
            model=ollama_model,
        )
    return AskResult(question=question, hits=hits, answer=answer, mode=mode)


def _load_chunks(path: Path):
    path = Path(path)
    if path.suffix.lower() == ".jsonl":
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    yield json.loads(line)
        return
    if path.suffix.lower() in {".parquet", ".pq"}:
        import duckdb

        connection = duckdb.connect()
        try:
            relation = connection.execute(f"SELECT * FROM read_parquet('{path.as_posix()}')")
            columns = [item[0] for item in relation.description]
            for values in relation.fetchall():
                yield dict(zip(columns, values))
        finally:
            connection.close()
        return
    raise ValueError("Чанки должны быть в .jsonl или .parquet")


def _lexical_hits(rows: list[dict], question: str, *, top_k: int) -> list[AskHit]:
    q_tokens = set(_TOKEN.findall(question.casefold()))
    if not q_tokens:
        return []
    scored: list[tuple[float, dict]] = []
    for row in rows:
        blob = f"{row.get('title') or ''}\n{row.get('text') or ''}".casefold()
        tokens = set(_TOKEN.findall(blob))
        if not tokens:
            continue
        overlap = len(q_tokens & tokens)
        if not overlap:
            continue
        score = overlap / math.sqrt(len(q_tokens) * len(tokens))
        scored.append((score, row))
    scored.sort(key=lambda item: (-item[0], item[1].get("chunk_id") or ""))
    return [_as_hit(row, score) for score, row in scored[:top_k]]


def _vector_hits(rows: list[dict], question: str, *, top_k: int, model_name: str) -> list[AskHit]:
    from fast_parser.pipeline.ml_models import category_encoder, ml_available

    if not ml_available():
        raise RuntimeError("ml extra is required for embedding search")
    query = category_encoder(model_name).embed([question])[0]
    scored: list[tuple[float, dict]] = []
    for row in rows:
        vector = row.get("embedding")
        if not isinstance(vector, list) or not vector:
            continue
        scored.append((_cosine(query, vector), row))
    scored.sort(key=lambda item: (-item[0], item[1].get("chunk_id") or ""))
    return [_as_hit(row, score) for score, row in scored[:top_k]]


def _cosine(left, right) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(float(a) * float(b) for a, b in zip(left, right))
    na = math.sqrt(sum(float(a) * float(a) for a in left))
    nb = math.sqrt(sum(float(b) * float(b) for b in right))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _as_hit(row: dict, score: float) -> AskHit:
    return AskHit(
        chunk_id=str(row.get("chunk_id") or ""),
        score=float(score),
        title=str(row.get("title") or ""),
        source_name=str(row.get("source_name") or row.get("source") or ""),
        url=str(row.get("url") or ""),
        text=str(row.get("text") or ""),
        published_at=row.get("published_at"),
    )


def _ollama_answer(*, question: str, hits: list[AskHit], base_url: str, model: str) -> str:
    context = "\n\n".join(
        f"Источник: {hit.source_name}\nЗаголовок: {hit.title}\nТекст: {hit.text}\nURL: {hit.url}"
        for hit in hits
    )
    payload = {
        "model": model,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Отвечай по-русски только по приведённым фрагментам новостей. "
                    "Если данных мало — так и скажи. Не выдумывай факты."
                ),
            },
            {
                "role": "user",
                "content": f"Вопрос: {question}\n\nФрагменты:\n{context}",
            },
        ],
    }
    req = request.Request(
        f"{base_url}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=60) as response:
            body = json.loads(response.read().decode("utf-8"))
    except error.URLError as exc:
        raise RuntimeError(
            f"Ollama недоступна на {base_url}. Запустите локально или уберите --ollama."
        ) from exc
    message = body.get("message") or {}
    content = message.get("content")
    if not content:
        raise RuntimeError("Ollama вернула пустой ответ")
    return str(content).strip()
