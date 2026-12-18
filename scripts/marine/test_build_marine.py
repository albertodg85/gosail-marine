"""Unit tests for the marine job's network retries (python -m unittest, from scripts/marine)."""
import unittest
import urllib.error

import build_marine as bm


class Flaky:
    """Fails with the given errors in order, then returns "ok"."""

    def __init__(self, *errors: BaseException):
        self.errors = list(errors)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "err", {}, None)


class WithRetriesTest(unittest.TestCase):
    def setUp(self):
        self.sleeps: list[float] = []

    def run_it(self, fn, **kw):
        return bm.with_retries("test", fn, sleep=self.sleeps.append, **kw)

    def test_connection_reset_is_retried_with_backoff(self):
        # The failure of 30/11/2026: urlopen wraps the reset in a URLError.
        fn = Flaky(urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
                   ConnectionResetError(104, "reset"))
        self.assertEqual(self.run_it(fn), "ok")
        self.assertEqual(fn.calls, 3)
        self.assertEqual(self.sleeps, [5.0, 10.0])

    def test_timeouts_429_and_5xx_are_retried(self):
        fn = Flaky(TimeoutError("timed out"), http_error(429), http_error(503))
        self.assertEqual(self.run_it(fn), "ok")
        self.assertEqual(fn.calls, 4)

    def test_not_found_is_not_retried(self):
        fn = Flaky(http_error(404))
        with self.assertRaises(urllib.error.HTTPError):
            self.run_it(fn)
        self.assertEqual(fn.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_gives_up_after_the_last_attempt(self):
        fn = Flaky(*[ConnectionResetError("reset")] * bm.RETRY_ATTEMPTS)
        with self.assertRaises(ConnectionResetError):
            self.run_it(fn)
        self.assertEqual(fn.calls, bm.RETRY_ATTEMPTS)
        self.assertEqual(self.sleeps, [5.0, 10.0, 20.0])

    def test_programming_errors_are_not_retried(self):
        fn = Flaky(KeyError("timeChunked"))
        with self.assertRaises(KeyError):
            self.run_it(fn)
        self.assertEqual(fn.calls, 1)


if __name__ == "__main__":
    unittest.main()
