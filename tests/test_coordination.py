"""
test_coordination.py
====================
Rate limits and leases shared across workers (config/coordination.py): the sliding-window
arithmetic, the in-memory store, the database statements and the fall-back when the
database can't be reached.
"""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from config import coordination as co


class TestSlidingWindowEstimate(unittest.TestCase):
    """retry_after(current, previous, max, window, elapsed) -> seconds to wait or None."""

    def test_within_the_limit(self):
        self.assertIsNone(co.retry_after(3, 0, 3, 60, 10))
        # 4 last window, half of it still overlaps: 2 + 1 = 3 <= 3
        self.assertIsNone(co.retry_after(1, 4, 3, 60, 30))

    def test_over_because_of_the_previous_window(self):
        # 4 * (1 - 10/60) + 1 = 4.33 > 3: wait until 4 * (1 - t/60) + 1 <= 3, t = 30s, so 20s more
        self.assertEqual(co.retry_after(1, 4, 3, 60, 10), 20)

    def test_over_in_this_window_alone_waits_for_the_next(self):
        self.assertEqual(co.retry_after(4, 0, 3, 60, 15), 45)

    def test_never_less_than_a_second(self):
        self.assertEqual(co.retry_after(4, 0, 3, 60, 59.9), 1)


class TestMemoryStore(unittest.TestCase):
    def setUp(self):
        co.reset_rate_limits()
        co.reset_leases()
        self.env = patch.dict(os.environ, {"COORDINATION_STORE": "memory"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_rate_limit_counts_per_bucket_and_key(self):
        for _ in range(2):
            self.assertIsNone(co.hit("b", "k", 2, 60))
        self.assertIsNotNone(co.hit("b", "k", 2, 60))
        self.assertIsNone(co.hit("b", "other", 2, 60))
        self.assertIsNone(co.hit("other", "k", 2, 60))

    def test_lease_is_exclusive_until_released(self):
        token = co.acquire_lease("generation", "u1", 60)
        self.assertIsNotNone(token)
        self.assertIsNone(co.acquire_lease("generation", "u1", 60))
        self.assertIsNotNone(co.acquire_lease("generation", "u2", 60))   # someone else
        self.assertIsNotNone(co.acquire_lease("chisel", "u1", 60))       # another kind
        co.release_lease("generation", "u1", "not-the-token")             # only the holder releases
        self.assertIsNone(co.acquire_lease("generation", "u1", 60))
        co.release_lease("generation", "u1", token)
        self.assertIsNotNone(co.acquire_lease("generation", "u1", 60))

    def test_expired_lease_can_be_taken(self):
        self.assertIsNotNone(co.acquire_lease("generation", "u1", 0))
        self.assertIsNotNone(co.acquire_lease("generation", "u1", 60))


class TestDatabaseStore(unittest.TestCase):
    def setUp(self):
        co.reset_rate_limits()
        co.reset_leases()
        self.env = patch.dict(os.environ, {"COORDINATION_STORE": "database"})
        self.env.start()
        self.conn = MagicMock()
        engine = MagicMock()
        engine.begin.return_value.__enter__.return_value = self.conn
        self.engine = patch.object(co, "_engine", return_value=engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()
        self.env.stop()

    def test_hit_within_limit_is_one_statement(self):
        self.conn.execute.return_value.one.return_value = (1, 0)
        with patch.object(co.random, "random", return_value=1.0):   # no cleanup this time
            self.assertIsNone(co.hit("login", "1.2.3.4", 10, 60))
        self.assertEqual(self.conn.execute.call_count, 1)
        sql, params = str(self.conn.execute.call_args.args[0]), self.conn.execute.call_args.args[1]
        self.assertIn("ON CONFLICT (bucket, key, window_start) DO UPDATE", sql)
        self.assertEqual(params["start"] % 60, 0)
        self.assertEqual(params["prev"], params["start"] - 60)

    def test_refused_hit_is_not_counted(self):
        self.conn.execute.return_value.one.return_value = (11, 0)
        with patch.object(co.random, "random", return_value=1.0):
            self.assertIsNotNone(co.hit("login", "1.2.3.4", 10, 60))
        self.assertIn("count = count - 1", str(self.conn.execute.call_args.args[0]))

    def test_lease_taken_only_when_free_or_expired(self):
        self.conn.execute.return_value.scalar.side_effect = lambda: self.conn.execute.call_args.args[1]["token"]
        token = co.acquire_lease("generation", "u1", 900)
        self.assertIsNotNone(token)
        sql = str(self.conn.execute.call_args.args[0])
        self.assertIn("WHERE leases.expires_at < now()", sql)

        self.conn.execute.return_value.scalar.side_effect = None
        self.conn.execute.return_value.scalar.return_value = None   # someone else holds it
        self.assertIsNone(co.acquire_lease("generation", "u1", 900))

    def test_release_deletes_only_our_lease(self):
        co.release_lease("generation", "u1", "abc")
        sql, params = str(self.conn.execute.call_args.args[0]), self.conn.execute.call_args.args[1]
        self.assertIn("token = :token", sql)
        self.assertEqual(params["token"], "abc")

    def test_database_outage_falls_back_to_memory(self):
        self.engine.stop()
        broken = MagicMock()
        broken.begin.side_effect = Exception("connection refused")
        with patch.object(co, "_engine", return_value=broken):
            self.assertIsNone(co.hit("b", "k", 1, 60))
            self.assertIsNotNone(co.hit("b", "k", 1, 60))      # still limited, by this worker
            token = co.acquire_lease("generation", "u1", 60)
            self.assertTrue(token.startswith("mem-"))
            self.assertIsNone(co.acquire_lease("generation", "u1", 60))
            co.release_lease("generation", "u1", token)         # released from memory
            self.assertIsNotNone(co.acquire_lease("generation", "u1", 60))
        self.engine.start()


if __name__ == "__main__":
    unittest.main()
