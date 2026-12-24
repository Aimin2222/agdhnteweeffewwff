"""fix209 tests: deterministic pre-detection (DeepSeek round1 P0)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "montage_studio"))
sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "stage"))

import stabilize209 as s209
import trajectory_stabilize as traj


class WindowTests(unittest.TestCase):
    def test_attempt4_inversion_detected(self):
        p = s209.validate_window(1087.525, 1083.937, 1081.437,
                                 side="victim")
        self.assertTrue(any("window_inverted" in x for x in p))

    def test_chunk3_after_kill_detected(self):
        p = s209.validate_window(1087.533, 1090.0, 1081.437,
                                 side="victim")
        self.assertTrue(any("window_after_kill" in x for x in p))

    def test_valid_windows_clean(self):
        self.assertEqual(
            s209.validate_window(1078.0, 1083.937, 1081.437,
                                 side="victim"), [])
        shot = {"start": 1078.0, "end": 1092.0,
                "events": [{"killer": "A", "victim": "B",
                            "time": 1081.437}]}
        self.assertEqual(s209.shot_window_problems(shot), [])

    def test_preflight_inverted_no_capture(self):
        calls = []

        def sampler(name, s, e, side):
            calls.append((name, s, e, side))
            return [(s, (0, 0, 0)), (e, (1, 1, 1))]

        # shot start after kill+2.5 -> victim window inverted
        shots = [{"shot_id": "shot-003", "start": 1087.533,
                  "end": 1094.0,
                  "events": [{"killer": "A", "victim": "B",
                              "time": 1081.437}]}]
        res = traj.preflight(shots, sampler, progress=lambda *a: None)
        self.assertEqual(calls, [])  # capture mock 0 calls
        self.assertEqual(len(res["failed"]), 2)  # killer+victim both after kill
        self.assertIn("window", res["failed"][0][2])


class ChunkTests(unittest.TestCase):
    def test_context_identity(self):
        ctx = {"killer": "A", "victim": "B", "kill_time": 1081.437}
        self.assertEqual(s209.chunk_context_problems(
            [1078, 1084, 1090], [ctx, dict(ctx)]), [])
        bad = dict(ctx, victim="C")
        p = s209.chunk_context_problems([1078, 1084, 1090],
                                        [ctx, bad])
        self.assertTrue(any("context_mismatch" in x for x in p))

    def test_gap_continuity(self):
        self.assertEqual(s209.chunk_gap_problems(
            [(0, 6.5), (6.5, 13.0)]), [])
        self.assertTrue(s209.chunk_gap_problems(
            [(0, 6.5), (8.0, 13.0)]))


class ProbeTests(unittest.TestCase):
    def _info(self, sar="1:1"):
        return {"width": 1920, "height": 1080, "pix_fmt": "yuv420p",
                "fps": 60.0, "time_base": "1/60", "sar": sar}

    def test_sar_mismatch_pre_concat(self):
        p = s209.probe_mismatch_problems(
            [self._info(), self._info(sar="800:801")])
        self.assertTrue(any("sar=" in x for x in p))

    def test_clean_probe(self):
        self.assertEqual(s209.probe_mismatch_problems(
            [self._info(), self._info()]), [])


class PromptTests(unittest.TestCase):
    def test_hash_guard_duplicate(self):
        g = s209.PromptGuard()
        _, d1 = g.check("prompt A")
        _, d2 = g.check("prompt A")
        _, d3 = g.check("prompt B")
        self.assertFalse(d1)
        self.assertTrue(d2)
        self.assertFalse(d3)

    def test_corrective_contains_error_and_ids(self):
        txt = s209.corrective_suffix(
            ["shot-005:fx_min:climax_finale_needs_fx"],
            prev_output={"techniques": ["wide_establish"]},
            eligible_ids=["fx_beat_pulse", "fx_mosaic"],
            attempt=2)
        self.assertIn("fx_min", txt)
        self.assertIn("fx_beat_pulse", txt)
        self.assertIn("wide_establish", txt)
        txt3 = s209.corrective_suffix(["fx_min"], attempt=3)
        self.assertNotEqual(txt, txt3)


class FenceTests(unittest.TestCase):
    def test_stale_failure_fenced(self):
        f = s209.GenerationFence()
        self.assertTrue(f.record("shot-003", 2, True, "retry ok"))
        self.assertFalse(f.record("shot-003", 1, False, "stale"))
        self.assertEqual(f.failed_shots(), [])
        self.assertTrue(f.record("shot-004", 1, False, "real"))
        self.assertEqual(f.failed_shots(), ["shot-004"])


class CacheKeyTests(unittest.TestCase):
    def test_key_covers_inputs(self):
        a = {"model": "m", "prompt": "p", "temperature": 0.85,
             "seed": 1, "replay": "r"}
        b = dict(a, temperature=0.5)
        self.assertNotEqual(s209.cache_key(a), s209.cache_key(b))
        header = {"key": s209.cache_key(a), "inputs": a}
        self.assertTrue(s209.cache_header_ok(header, a))
        self.assertFalse(s209.cache_header_ok(header, b))


if __name__ == "__main__":
    unittest.main()
