"""Client for an OpenAI-compatible embeddings endpoint"""
from __future__ import annotations

import os

import requests
from dotenv import load_dotenv

load_dotenv(override=True)


def embed_texts(texts: list[str], *, task: str | None = None) -> list[list[float]]:
    if not texts:
        return []

    api_key = os.getenv("EMBEDDING_API_KEY", "").strip()
    if not api_key:
        raise ValueError("EMBEDDING_API_KEY is required to index/search the FAQ")
    base_url = os.getenv("EMBEDDING_BASE_URL", "https://api.openai.com/v1").strip()
    model = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small").strip()
    if not base_url or not model:
        raise ValueError("EMBEDDING_BASE_URL and EMBEDDING_MODEL must not be empty")

    endpoint = base_url.rstrip("/")
    if endpoint.endswith("/chat/completions"):
        endpoint = endpoint[: -len("/chat/completions")] + "/embeddings"
    elif not endpoint.endswith("/embeddings"):
        endpoint += "/embeddings"

    vectors: list[list[float] | None] = [None] * len(texts)
    for offset in range(0, len(texts), 64):
        batch = texts[offset : offset + 64]
        response = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "input": batch,
                **({"task": task, "normalized": True} if task else {}),
            },
            timeout=(10, 60),
        )
        response.raise_for_status()
        payload = response.json()
        for item in payload.get("data", []):
            index = item.get("index")
            embedding = item.get("embedding")
            if not isinstance(index, int) or not 0 <= index < len(batch):
                raise ValueError("Embedding provider returned an invalid item index")
            if not isinstance(embedding, list) or not all(
                isinstance(value, (int, float)) for value in embedding
            ):
                raise ValueError("Embedding provider returned an invalid vector")
            vectors[offset + index] = [float(value) for value in embedding]

    if any(vector is None for vector in vectors):
        raise ValueError("Embedding provider returned an incomplete response")
    return [vector for vector in vectors if vector is not None]
