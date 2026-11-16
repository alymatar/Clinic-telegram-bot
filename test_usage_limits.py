import os
import threading
import unittest
from unittest.mock import patch

import usage_limits
from database.connection import connect


class UsageLimitTests(unittest.TestCase):
    def setUp(self):
        with connect() as connection:
            connection.execute("TRUNCATE llm_usage_events RESTART IDENTITY")

    def count(self, user_id):
        with connect() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM llm_usage_events WHERE user_id=?",
                (str(user_id),),
            ).fetchone()[0]

    def test_per_minute_limit_blocks_excess_requests(self):
        for second in (0, 1, 2):
            allowed, _, _ = usage_limits.check_and_record_request(
                10, per_minute_limit=3, per_24h_limit=10, now=1000 + second
            )
            self.assertTrue(allowed)
        allowed, retry, limit_type = usage_limits.check_and_record_request(
            10, per_minute_limit=3, per_24h_limit=10, now=1004
        )
        self.assertFalse(allowed)
        self.assertEqual(limit_type, "minute")
        self.assertGreater(retry, 0)
        self.assertEqual(self.count(10), 3)

    def test_minute_window_expires(self):
        for second in (0, 1):
            self.assertTrue(usage_limits.check_and_record_request(10, 2, 10, now=1000 + second)[0])
        self.assertTrue(usage_limits.check_and_record_request(10, 2, 10, now=1061)[0])

    def test_daily_limit_is_rolling_24_hours(self):
        self.assertTrue(usage_limits.check_and_record_request(10, 10, 2, now=1000)[0])
        self.assertTrue(usage_limits.check_and_record_request(10, 10, 2, now=1001)[0])
        allowed, retry, limit_type = usage_limits.check_and_record_request(10, 10, 2, now=1002)
        self.assertFalse(allowed)
        self.assertEqual(limit_type, "24-hour")
        self.assertGreater(retry, 0)
        self.assertTrue(usage_limits.check_and_record_request(10, 10, 2, now=87401)[0])

    def test_limits_are_independent_per_user(self):
        for _ in range(2):
            self.assertTrue(usage_limits.check_and_record_request(10, 2, 5, now=1000)[0])
        self.assertFalse(usage_limits.check_and_record_request(10, 2, 5, now=1000)[0])
        self.assertTrue(usage_limits.check_and_record_request(20, 2, 5, now=1000)[0])

    def test_concurrent_requests_cannot_exceed_limit(self):
        barrier = threading.Barrier(10)
        results, errors = [], []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait()
                result = usage_limits.check_and_record_request(55, 3, 20, now=5000)[0]
                with lock:
                    results.append(result)
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(results.count(True), 3)
        self.assertEqual(results.count(False), 7)
        self.assertEqual(self.count(55), 3)

    def test_invalid_user_and_limits_rejected(self):
        for value in (None, "", "  ", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                usage_limits.check_and_record_request(value, 2, 5, now=1000)
        for value in (0, -1, True, 1.5, "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                usage_limits.check_and_record_request(1, value, 5, now=1000)

    def test_input_length_accepts_boundary_and_rejects_over_limit(self):
        with patch.dict(os.environ, {"LLM_MAX_INPUT_CHARS": "2000"}):
            self.assertEqual(usage_limits.validate_input_length("x" * 1999), 1999)
            self.assertEqual(usage_limits.validate_input_length("x" * 2000), 2000)
            with self.assertRaises(usage_limits.InputTooLong):
                usage_limits.validate_input_length("x" * 2001)

    def test_environment_settings_and_input_limit(self):
        with patch.dict(os.environ, {
            "LLM_USER_REQUESTS_PER_MINUTE": "7",
            "LLM_USER_REQUESTS_PER_24H": "70",
            "LLM_MAX_INPUT_CHARS": "2000",
        }):
            self.assertEqual(usage_limits.get_user_limits(), (7, 70))
            self.assertEqual(usage_limits.get_max_input_chars(), 2000)
        with patch.dict(os.environ, {"LLM_MAX_INPUT_CHARS": "0"}):
            with self.assertRaises(ValueError):
                usage_limits.get_max_input_chars()


if __name__ == "__main__":
    unittest.main()
