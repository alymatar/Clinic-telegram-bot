"""SQLite storage for FAQ chunks and their embeddings"""
from __future__ import annotations

import os
import sqlite3

import sqlite_vec

from app.database.connection import connect_sqlite
from app.database.paths import PROJECT_ROOT


def _database_path() -> str:
    configured = os.getenv("FAQ_VECTOR_DATABASE_PATH", "").strip()
    if not configured:
        raise ValueError("FAQ_VECTOR_DATABASE_PATH is required")
    path = os.path.expanduser(configured)
    if not os.path.isabs(path):
        path = str(PROJECT_ROOT / path)
    return path


def _embedding_dimensions() -> int:
    raw_value = os.getenv("FAQ_EMBEDDING_DIMENSIONS", "").strip()
    if not raw_value:
        raise ValueError("FAQ_EMBEDDING_DIMENSIONS is required")
    try:
        dimensions = int(raw_value)
    except ValueError as exc:
        raise ValueError("FAQ_EMBEDDING_DIMENSIONS must be a positive integer") from exc
    if dimensions <= 0:
        raise ValueError("FAQ_EMBEDDING_DIMENSIONS must be a positive integer")
    return dimensions


def connect_vector_database() -> sqlite3.Connection:
    dimensions = _embedding_dimensions()
    connection = connect_sqlite(_database_path())
    connection.enable_load_extension(True)
    try:
        sqlite_vec.load(connection)
    finally:
        connection.enable_load_extension(False)

    connection.execute(
        """CREATE TABLE IF NOT EXISTS faq_chunks (
            chunk_id INTEGER PRIMARY KEY,
            source TEXT NOT NULL,
            section TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL
        )"""
    )
    connection.execute(
        f"""CREATE VIRTUAL TABLE IF NOT EXISTS faq_embeddings USING vec0(
            chunk_id INTEGER PRIMARY KEY,
            embedding FLOAT[{dimensions}] distance_metric=cosine
        )"""
    )
    connection.commit()
    return connection


def encode_embedding(embedding: list[float]) -> bytes:
    dimensions = _embedding_dimensions()
    if len(embedding) != dimensions:
        raise ValueError(
            f"Expected {dimensions} embedding values, got {len(embedding)}"
        )
    return sqlite_vec.serialize_float32(embedding)


def replace_faq_index(source: str, chunks: list[tuple[str, str]], embeddings: list[list[float]]) -> None:
    """Atomically replace stored FAQ chunks and vectors after indexing succeeds"""
    if len(chunks) != len(embeddings):
        raise ValueError("Every FAQ chunk must have exactly one embedding")

    encoded = [encode_embedding(vector) for vector in embeddings]
    connection = connect_vector_database()
    try:
        with connection:
            connection.execute("DELETE FROM faq_embeddings")
            connection.execute("DELETE FROM faq_chunks")
            for (section, content), vector in zip(chunks, encoded):
                cursor = connection.execute(
                    "INSERT INTO faq_chunks (source, section, content) VALUES (?, ?, ?)",
                    (source, section, content),
                )
                chunk_id = cursor.lastrowid
                connection.execute(
                    "INSERT INTO faq_embeddings (chunk_id, embedding) VALUES (?, ?)",
                    (chunk_id, vector),
                )
    finally:
        connection.close()


def search_faq_vectors(embedding: list[float], *, limit: int, max_distance: float) -> list[str]:
    if limit <= 0:
        raise ValueError("FAQ vector result limit must be positive")
    if not 0 <= max_distance <= 2:
        raise ValueError("Cosine distance cutoff must be between 0 and 2")

    connection = connect_vector_database()
    try:
        rows = connection.execute(
            """SELECT faq_chunks.section, faq_chunks.content, nearest.distance
               FROM (
                   SELECT chunk_id, distance
                   FROM faq_embeddings
                   WHERE embedding MATCH ? AND k = ?
                   ORDER BY distance
               ) AS nearest
               JOIN faq_chunks ON faq_chunks.chunk_id = nearest.chunk_id
               WHERE nearest.distance <= ?
               ORDER BY nearest.distance""",
            (encode_embedding(embedding), limit, max_distance),
        ).fetchall()
        return [
            f"[{section}]\n{content}" if section else content
            for section, content, _distance in rows
        ]
    finally:
        connection.close()
