import asyncio
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.repositories import idempotency


class UpdateIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "clinic.sqlite3"
        self.db_patch = patch.object(idempotency, "DB", self.database)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def rows(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return connection.execute(
                "SELECT update_id, status, received_at, completed_at, error_type "
                "FROM telegram_processed_updates ORDER BY update_id"
            ).fetchall()

    def test_first_claim_succeeds_and_duplicate_is_rejected(self):
        self.assertTrue(idempotency.claim_update(12345))
        self.assertFalse(idempotency.claim_update(12345))
        self.assertEqual(self.rows()[0][1], "processing")

    def test_concurrent_claims_allow_exactly_one_winner(self):
        barrier = threading.Barrier(8)
        results = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait()
                result = idempotency.claim_update(9001)
                with lock:
                    results.append(result)
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_completed_and_failed_updates_are_terminal(self):
        self.assertTrue(idempotency.claim_update(1))
        self.assertTrue(idempotency.mark_update_completed(1))
        self.assertFalse(idempotency.mark_update_failed(1, RuntimeError()))
        self.assertFalse(idempotency.claim_update(1))

        self.assertTrue(idempotency.claim_update(2))
        self.assertTrue(idempotency.mark_update_failed(2, ValueError()))
        self.assertFalse(idempotency.mark_update_completed(2))
        self.assertFalse(idempotency.claim_update(2))
        self.assertEqual(self.rows()[0][1], "completed")
        self.assertEqual(self.rows()[1][1:], ("failed", self.rows()[1][2], self.rows()[1][3], "ValueError"))

    def test_invalid_update_ids_are_rejected(self):
        for value in (-1, True, 1.5, "123", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    idempotency.claim_update(value)

    def test_cleanup_removes_old_terminal_rows_but_never_processing(self):
        for update_id in (10, 11, 12):
            self.assertTrue(idempotency.claim_update(update_id))
        idempotency.mark_update_completed(10)
        idempotency.mark_update_failed(11, RuntimeError())
        with closing(sqlite3.connect(self.database)) as connection, connection:
            old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="seconds")
            connection.execute(
                "UPDATE telegram_processed_updates SET completed_at=? WHERE update_id IN (10, 11)", (old,)
            )

        self.assertEqual(idempotency.cleanup_processed_updates(retention_days=30), 2)
        remaining = self.rows()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0][0:2], (12, "processing"))

    def test_cleanup_rejects_invalid_retention(self):
        for value in (0, -1, True, 1.5, "30"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    idempotency.cleanup_processed_updates(value)


class IdempotentHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "clinic.sqlite3"
        self.db_patch = patch.object(idempotency, "DB", self.database)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    async def test_duplicate_handler_call_executes_body_once(self):
        calls = []

        @idempotency.idempotent_update
        async def handler(update, context):
            calls.append(update.update_id)
            return "done"

        update = SimpleNamespace(update_id=777)
        self.assertEqual(await handler(update, None), "done")
        self.assertIsNone(await handler(update, None))
        self.assertEqual(calls, [777])
        self.assertEqual(self._status(777), "completed")

    async def test_handler_exception_is_recorded_and_duplicate_is_not_replayed(self):
        calls = []

        @idempotency.idempotent_update
        async def handler(update, context):
            calls.append(update.update_id)
            raise RuntimeError("expected test failure")

        update = SimpleNamespace(update_id=778)
        with self.assertRaisesRegex(RuntimeError, "expected test failure"):
            await handler(update, None)
        self.assertIsNone(await handler(update, None))
        self.assertEqual(calls, [778])
        self.assertEqual(self._status(778), "failed")

    async def test_missing_update_id_fails_before_handler_body(self):
        calls = []

        @idempotency.idempotent_update
        async def handler(update, context):
            calls.append(True)

        with self.assertRaises(ValueError):
            await handler(SimpleNamespace(update_id=None), None)
        self.assertEqual(calls, [])

    def _status(self, update_id):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            return connection.execute(
                "SELECT status FROM telegram_processed_updates WHERE update_id=?", (update_id,)
            ).fetchone()[0]


if __name__ == "__main__":
    unittest.main()
