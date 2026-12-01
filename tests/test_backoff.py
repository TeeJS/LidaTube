import sys
import os
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from _backoff import BackoffSession, BackoffExhausted, BackoffStopped


class TestBackoffSession(unittest.TestCase):
    def setUp(self):
        self.ev = threading.Event()
        self.session = BackoffSession(self.ev)
        self.session.INITIAL_WAIT = 0.1
        self.session.MAX_WAIT = 0.2

    def test_wait_interrupted_by_stop(self):
        threading.Timer(0.05, self.ev.set).start()
        try:
            self.session.wait()
            self.fail("Expected BackoffStopped")
        except BackoffStopped:
            pass

    def test_exhaustion(self):
        self.session.MAX_ATTEMPTS = 3
        for _ in range(3):
            self.session.wait()
        with self.assertRaises(BackoffExhausted):
            self.session.wait()

    def test_success_resets(self):
        self.session.MAX_ATTEMPTS = 3
        for _ in range(2):
            self.session.wait()
        self.session.success()
        self.assertEqual(self.session._consecutive, 0)
        self.assertFalse(self.session.exhausted)

    def test_classification_yt_dlp(self):
        exc = Exception("HTTP Error 429: Too Many Requests")
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_ytmusicapi(self):
        exc = Exception("Server returned HTTP 429: Too Many Requests.\nerror")
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_bot_straight(self):
        exc = Exception("Sign in to confirm you're not a bot")
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_bot_curly(self):
        exc = Exception("Sign in to confirm you\u2019re not a bot")
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_normal(self):
        exc = Exception("Video unavailable")
        self.assertFalse(self.session.is_rate_limit_error(exc))

    def test_classification_track_title_429(self):
        exc = Exception("Error downloading 429 Ways to Die")
        self.assertFalse(self.session.is_rate_limit_error(exc))

    def test_classification_requests_http_error(self):
        class FakeResponse:
            status_code = 429
        exc = Exception("429 Client Error")
        exc.response = FakeResponse()
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_requests_429_no_message(self):
        class FakeResponse:
            status_code = 429
        exc = Exception("")
        exc.response = FakeResponse()
        self.assertTrue(self.session.is_rate_limit_error(exc))

    def test_classification_no_bare_429(self):
        exc = Exception("Track 429 not found in search results")
        self.assertFalse(self.session.is_rate_limit_error(exc))

    def test_run_success(self):
        def ok():
            return 42
        self.assertEqual(self.session.run(ok), 42)

    def test_run_retries_on_rate_limit(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise Exception("HTTP Error 429: Too Many Requests")
            return "done"

        self.assertEqual(self.session.run(flaky), "done")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self.session._consecutive, 0)

    def test_run_reraises_non_rate_limit(self):
        def broken():
            raise ValueError("not a rate limit")

        with self.assertRaises(ValueError):
            self.session.run(broken)

    def test_run_raises_exhausted(self):
        self.session.MAX_ATTEMPTS = 2

        def always_429():
            raise Exception("HTTP Error 429: Too Many Requests")

        with self.assertRaises(BackoffExhausted):
            self.session.run(always_429)

    def test_exhausted_message(self):
        self.session.MAX_ATTEMPTS = 1
        self.session2 = BackoffSession(
            self.ev,
            exhausted_message="AcoustID is refusing lookups",
        )
        self.session2.INITIAL_WAIT = 0.1
        self.session2.MAX_WAIT = 0.2
        self.session2.MAX_ATTEMPTS = 1
        self.session2.wait()
        with self.assertRaises(BackoffExhausted) as ctx:
            self.session2.wait()
        self.assertIn("AcoustID is refusing lookups", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
