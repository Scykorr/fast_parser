"""Split article text into overlapping chunks for local RAG."""

from __future__ import annotations

from fast_parser.textutil import normalize_ws

DEFAULT_SIZE = 800
DEFAULT_OVERLAP = 120


def chunk_text(
    text: str,
    *,
    size: int = DEFAULT_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> list[str]:
    """Cut plain text into windows of about ``size`` characters.

    Prefers paragraph boundaries. Overlap keeps a short shared tail so a
    sentence split across two chunks stays recoverable. Empty input yields
    no chunks.
    """
    body = normalize_ws(text or "")
    if not body:
        return []
    size = max(200, size)
    overlap = max(0, min(overlap, size // 2))
    if len(body) <= size:
        return [body]

    paragraphs = [part.strip() for part in body.replace("\r", "").split("\n") if part.strip()]
    if not paragraphs:
        paragraphs = [body]

    pieces: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if not current:
            current = paragraph
            continue
        candidate = f"{current} {paragraph}"
        if len(candidate) <= size:
            current = candidate
            continue
        pieces.extend(_windows(current, size=size, overlap=overlap))
        current = paragraph
    if current:
        pieces.extend(_windows(current, size=size, overlap=overlap))
    return pieces or [body[:size]]


def _windows(text: str, *, size: int, overlap: int) -> list[str]:
    if len(text) <= size:
        return [text]
    step = max(1, size - overlap)
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind(" ", start + size // 2, end)
            if cut > start:
                end = cut
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + step)
    return out
