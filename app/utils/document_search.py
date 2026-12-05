import os

from app.repositories.faq_vectors import search_faq_vectors
from app.services.embeddings import embed_texts


def search_document(query):
    if not query or not query.strip():
        return []

    max_distance = float(os.getenv("FAQ_MAX_COSINE_DISTANCE", "0.55").strip())
    model = os.getenv("EMBEDDING_MODEL", "").lower()
    task = "retrieval.query" if "jina" in model else None
    query_embedding = embed_texts([query], task=task)[0]
    return search_faq_vectors(query_embedding, limit=4, max_distance=max_distance)


if __name__ == "__main__":
    print(search_document("What are the clinic's opening hours?"))
