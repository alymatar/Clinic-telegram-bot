"""Chunk and index the configured clinic FAQ into SQLite vector storage"""
from __future__ import annotations

import re
import os
from pathlib import Path

from app.config.settings import load_config
from app.repositories.faq_vectors import replace_faq_index
from app.services.embeddings import embed_texts

MAX_CHUNK_CHARS = 1200


def chunk_faq(content: str) -> list[tuple[str, str]]:
    """Group FAQ paragraphs by Markdown heading and keep chunks manageable"""
    chunks: list[tuple[str, str]] = []
    heading = "FAQ"
    paragraphs: list[str] = []

    def flush() -> None:
        nonlocal paragraphs
        current = ""
        for paragraph in paragraphs:
            if len(paragraph) > MAX_CHUNK_CHARS:
                if current:
                    chunks.append((heading, current))
                    current = ""
                sentences = re.split(r"(?<=[.!?؟])\s+", paragraph)
                piece = ""
                for sentence in sentences:
                    if piece and len(piece) + len(sentence) + 1 > MAX_CHUNK_CHARS:
                        chunks.append((heading, piece))
                        piece = ""
                    piece = f"{piece} {sentence}".strip()
                if piece:
                    chunks.append((heading, piece))
            elif current and len(current) + len(paragraph) + 2 > MAX_CHUNK_CHARS:
                chunks.append((heading, current))
                current = paragraph
            else:
                current = f"{current}\n\n{paragraph}".strip()
        if current:
            chunks.append((heading, current))
        paragraphs = []

    for block in re.split(r"\n\s*\n", content):
        block = block.strip()
        if not block:
            continue
        lines = block.splitlines()
        if lines[0].lstrip().startswith("#"):
            flush()
            heading = lines[0].lstrip().lstrip("#").strip() or "FAQ"
            body = "\n".join(lines[1:]).strip()
            if body:
                paragraphs.append(body)
        else:
            paragraphs.append(block)
    flush()
    return chunks


def index_faq(path: str | Path | None = None) -> int:
    """Generate vectors and atomically replace the FAQ vector index"""
    if path is None:
        path = load_config()["document_path"]
    faq_path = Path(path).expanduser().resolve()
    content = faq_path.read_text(encoding="utf-8")
    chunks = chunk_faq(content)
    if not chunks:
        raise ValueError("The FAQ file has no indexable content")

    model = os.getenv("EMBEDDING_MODEL", "").lower()
    task = "retrieval.passage" if "jina" in model else None
    embeddings = embed_texts([text for _, text in chunks], task=task)
    replace_faq_index(str(faq_path), chunks, embeddings)
    return len(chunks)


if __name__ == "__main__":
    count = index_faq()
    print(f"Indexed {count} FAQ chunks")
