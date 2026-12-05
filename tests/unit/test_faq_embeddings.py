import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.repositories import faq_vectors
from app.services import embeddings, faq_indexer
from app.utils import document_search


class EmbeddingClientTests(unittest.TestCase):
    def test_jina_retrieval_task_and_chat_url_are_sent(self):
        response = Mock()
        response.json.return_value = {
            "data": [
                {"index": 1, "embedding": [4.0, 5.0]},
                {"index": 0, "embedding": [1.0, 2.0]},
            ]
        }
        with patch.dict(os.environ, {
            "EMBEDDING_API_KEY": "test-key",
            "EMBEDDING_BASE_URL": "https://example.test/v1/chat/completions",
            "EMBEDDING_MODEL": "jina/jina-embeddings-v5-omni-small",
        }), patch.object(embeddings.requests, "post", return_value=response) as post:
            result = embeddings.embed_texts(
                ["question", "passage"], task="retrieval.query"
            )

        self.assertEqual(result, [[1.0, 2.0], [4.0, 5.0]])
        self.assertEqual(post.call_args.args[0], "https://example.test/v1/embeddings")
        self.assertEqual(post.call_args.kwargs["json"], {
            "model": "jina/jina-embeddings-v5-omni-small",
            "input": ["question", "passage"],
            "task": "retrieval.query",
            "normalized": True,
        })

    def test_openai_compatible_request_omits_jina_task_fields(self):
        response = Mock()
        response.json.return_value = {"data": [{"index": 0, "embedding": [1.0]}]}
        with patch.dict(os.environ, {
            "EMBEDDING_API_KEY": "test-key",
            "EMBEDDING_BASE_URL": "https://example.test/v1",
            "EMBEDDING_MODEL": "text-embedding-3-small",
        }), patch.object(embeddings.requests, "post", return_value=response) as post:
            embeddings.embed_texts(["text"])

        self.assertEqual(post.call_args.kwargs["json"], {
            "model": "text-embedding-3-small",
            "input": ["text"],
        })

    def test_missing_api_key_is_rejected(self):
        with patch.dict(os.environ, {
            "EMBEDDING_API_KEY": "",
            "EMBEDDING_BASE_URL": "https://example.test/v1",
            "EMBEDDING_MODEL": "test-model",
        }), self.assertRaisesRegex(ValueError, "EMBEDDING_API_KEY"):
            embeddings.embed_texts(["text"])


class FAQIndexerTests(unittest.TestCase):
    def test_chunks_preserve_markdown_heading_and_answer(self):
        chunks = faq_indexer.chunk_faq(
            "# Clinic FAQ\n\n## Opening Hours\nOpen weekdays, 9 to 5.\n\n"
            "## Prices\nConsultation costs 100."
        )

        self.assertEqual(chunks, [
            ("Opening Hours", "Open weekdays, 9 to 5."),
            ("Prices", "Consultation costs 100."),
        ])

    def test_indexer_uses_jina_passage_task_and_replaces_index(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            faq_path = Path(temp_dir) / "faq.md"
            faq_path.write_text("## Hours\nOpen weekdays.", encoding="utf-8")
            with patch.dict(os.environ, {"EMBEDDING_MODEL": "jina/test-model"}), \
                    patch.object(faq_indexer, "embed_texts", return_value=[[1.0, 0.0]]) as embed, \
                    patch.object(faq_indexer, "replace_faq_index") as replace:
                count = faq_indexer.index_faq(faq_path)

        self.assertEqual(count, 1)
        embed.assert_called_once_with(["Open weekdays."], task="retrieval.passage")
        replace.assert_called_once_with(
            str(faq_path.resolve()), [("Hours", "Open weekdays.")], [[1.0, 0.0]]
        )


class FAQVectorStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(os.environ, {
            "FAQ_VECTOR_DATABASE_PATH": str(Path(self.temp_dir.name) / "faq.sqlite3"),
            "FAQ_EMBEDDING_DIMENSIONS": "3",
        })
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def test_float32_encoding_uses_four_bytes_per_dimension(self):
        encoded = faq_vectors.encode_embedding([1.0, 0.0, -1.0])
        self.assertIsInstance(encoded, bytes)
        self.assertEqual(len(encoded), 12)

    def test_index_search_returns_nearest_passage_and_applies_cutoff(self):
        faq_vectors.replace_faq_index(
            "faq.md",
            [("Hours", "Open weekdays."), ("Prices", "Consultation costs 100.")],
            [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        )

        matches = faq_vectors.search_faq_vectors(
            [1.0, 0.0, 0.0], limit=4, max_distance=0.1
        )
        no_matches = faq_vectors.search_faq_vectors(
            [0.0, 0.0, 1.0], limit=4, max_distance=0.1
        )

        self.assertEqual(matches, ["[Hours]\nOpen weekdays."])
        self.assertEqual(no_matches, [])

    def test_embedding_dimension_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Expected 3 embedding values"):
            faq_vectors.encode_embedding([1.0, 0.0])


class FAQSearchWiringTests(unittest.TestCase):
    def test_search_uses_jina_query_task_and_configured_cutoff(self):
        with patch.dict(os.environ, {
            "EMBEDDING_MODEL": "jina/test-model",
            "FAQ_MAX_COSINE_DISTANCE": "0.55",
        }), patch.object(document_search, "embed_texts", return_value=[[1.0, 0.0]]) as embed, \
                patch.object(document_search, "search_faq_vectors", return_value=["hours"]) as search:
            result = document_search.search_document("opening hours")

        self.assertEqual(result, ["hours"])
        embed.assert_called_once_with(["opening hours"], task="retrieval.query")
        search.assert_called_once_with([1.0, 0.0], limit=4, max_distance=0.55)

    def test_blank_question_does_not_call_embedding_service(self):
        with patch.object(document_search, "embed_texts") as embed:
            self.assertEqual(document_search.search_document("  "), [])
        embed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
