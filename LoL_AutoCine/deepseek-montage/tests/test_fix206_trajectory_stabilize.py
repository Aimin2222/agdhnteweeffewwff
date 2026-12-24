import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "montage_studio"))
import trajectory_stabilize as ts  # noqa: E402

TRACK = [(0.0, (1.0, 2.0, 3.0)), (1.0, (4.0, 5.0, 6.0))]


class TestFix206(unittest.TestCase):
    def setUp(self):
        self.stats = ts.TrajStats()
        self.logs = []

    def test_timeout_then_success(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("timed out")
            return TRACK

        out = ts.sample_with_retry(
            fn, side="killer", name="A", progress=self.logs.append,
            policy=ts.RetryPolicy(attempts=6, rng=random.Random(1)),
            sleep=lambda s: None, stats=self.stats)
        self.assertEqual(out, TRACK)
        self.assertEqual(self.stats.attempts["killer"], 3)
        self.assertEqual(self.stats.timeouts, 2)
        self.assertTrue(any("kind=timeout" in l for l in self.logs))
        self.assertTrue(any("side=killer" in l and "ok" in l
                            for l in self.logs))

    def test_one_side_empty_retry_exhausts(self):
        def fn():
            raise ValueError("軌道サンプルが不足しています（1点）")

        with self.assertRaises(ValueError):
            ts.sample_with_retry(
                fn, side="victim", name="B", progress=self.logs.append,
                policy=ts.RetryPolicy(attempts=4, rng=random.Random(1)),
                sleep=lambda s: None, stats=self.stats)
        self.assertEqual(self.stats.attempts["victim"], 4)
        self.assertEqual(self.stats.empties, 4)

    def test_backoff_cap(self):
        p = ts.RetryPolicy(attempts=10, base_s=1.0, cap_s=20.0,
                           rng=random.Random(0))
        delays = [p.delay(i) for i in range(1, 11)]
        self.assertTrue(all(d <= 20.0 for d in delays))
        self.assertTrue(all(d >= 0.5 for d in delays))

    def test_cache_reuse_and_invalidation(self):
        with tempfile.TemporaryDirectory() as d:
            cache = ts.TrajectoryCache(d, stats=self.stats)
            self.assertIsNone(cache.get("r1", "A", 0, 10))
            self.assertTrue(cache.put("r1", "A", 0, 10, TRACK))
            self.assertEqual(cache.get("r1", "A", 0, 10), TRACK)
            # different replay / window = miss, never stale reuse
            self.assertIsNone(cache.get("r2", "A", 0, 10))
            self.assertIsNone(cache.get("r1", "A", 0, 11))
            self.assertEqual(self.stats.cache_hits, 1)
            self.assertEqual(self.stats.cache_misses, 3)
            # corrupt entry is a miss, not trusted
            for p in Path(d).glob("*.json"):
                p.write_text("not json", encoding="utf-8")
            self.assertIsNone(cache.get("r1", "A", 0, 10))

    def test_warmup_recovers_and_never_raises(self):
        calls = {"n": 0}

        def http(method, path, timeout=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise TimeoutError("cold")
            return {}

        self.assertTrue(ts.warm_up(http, progress=self.logs.append,
                                   sleep=lambda s: None,
                                   stats=self.stats))
        self.assertTrue(self.stats.warmup_ok)

        def dead(method, path, timeout=None):
            raise TimeoutError("dead")

        self.assertFalse(ts.warm_up(dead, progress=self.logs.append,
                                    attempts=2, sleep=lambda s: None,
                                    stats=self.stats))

    def test_preflight_collects_failures(self):
        shots = [
            {"shot_id": "shot-001", "start": 0, "end": 10,
             "events": [{"killer": "A", "victim": "B", "time": 5}]},
            {"shot_id": "shot-002", "start": 20, "end": 30,
             "events": [{"killer": "A", "victim": "C", "time": 25}]},
        ]

        def sampler(name, s, e, side):
            if name == "C":
                raise TimeoutError("timed out")
            return TRACK

        out = ts.preflight(shots, sampler, progress=self.logs.append,
                           stats=self.stats)
        self.assertEqual(out["ok"], ["shot-001"])
        self.assertEqual(len(out["failed"]), 1)
        self.assertEqual(out["failed"][0][:2], ("shot-002", "victim"))

    def test_switches(self):
        self.assertTrue(ts.stabilize_enabled({}))
        self.assertFalse(ts.stabilize_enabled(
            {"MONTAGE_TRAJ_STABILIZE": "0"}))
        self.assertFalse(ts.preflight_enabled(
            {"MONTAGE_TRAJ_PREFLIGHT": "0"}))
        self.assertTrue(ts.preflight_enabled({}))

    def test_classify(self):
        self.assertEqual(ts.classify_error(TimeoutError()), "timeout")
        self.assertEqual(ts.classify_error(
            ValueError("軌道サンプルが不足しています")), "empty")


if __name__ == "__main__":
    unittest.main()
