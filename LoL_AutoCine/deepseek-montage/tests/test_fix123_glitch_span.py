"""fix123: span-ratio glitch recalibration, per-shot phase,
25ms record-offset 1-shot experiment, repair cap target.

montage_18 evidence: strong-only repair (fix122) let 39
strong isolated frames back in; verified foreign frames are
d~=18-34 / span~=1-3 (weak tier).  fix123 keeps the fix122
strong/weak tiers (existing tests unchanged) and promotes
weak candidates with span < 0.15*dmin into the repair set.
"""
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc
from montage_studio import replay_film as rf


def _src(mod):
    return pathlib.Path(mod.__file__).read_text(encoding="utf-8")


def _frames_with(events, n=40, base=100):
    frames = [bytes([base]) * 100 for _ in range(n)]
    for idx, val in events.items():
        frames[idx] = bytes([val]) * 100
    return frames


class TestSpanPromotion(unittest.TestCase):
    def test_weak_tight_span_promoted(self):
        # d=20, span=0 -> weak tier but promoted to repair
        frames = _frames_with({5: 80}, n=10)
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["strong"], [])
        self.assertEqual(cls["weak"], [5])
        self.assertEqual(cls["promoted"], [5])
        self.assertEqual(cls["repair"], [5])
        self.assertEqual(
            oc.detect_isolated_frames(frames, tier="repair"), [5])
        # legacy default stays strong-only (fix122 contract)
        self.assertEqual(oc.detect_isolated_frames(frames), [])

    def test_weak_loose_span_not_promoted(self):
        # dmin=24, span=8 -> span_ratio 0.333: weak, not promoted
        frames = [bytes([100]) * 100, bytes([100]) * 100,
                  bytes([76]) * 100, bytes([108]) * 100,
                  bytes([108]) * 100]
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["weak"], [2])
        self.assertEqual(cls["promoted"], [])
        self.assertEqual(cls["repair"], [])

    def test_span_boundary_strict(self):
        # span == 0.15*dmin exactly is NOT promoted (strict <)
        # dmin=20 (100->80, 83->80 is 3? use neighbours 100/103:
        # d1=20, d2=23, span=3 = 0.15*20)
        frames = [bytes([100]) * 100, bytes([100]) * 100,
                  bytes([80]) * 100, bytes([103]) * 100,
                  bytes([103]) * 100]
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["promoted"], [])
        self.assertEqual(cls["candidates"][0]["span_ratio"], 0.15)

    def test_d_boundary_12_included(self):
        frames = _frames_with({3: 88}, n=8)  # d=12, span=0
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["promoted"], [3])
        self.assertEqual(cls["hist"]["12-20"], 1)

    def test_strong_survives(self):
        frames = _frames_with({2: 10, 5: 80}, n=10)
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["strong"], [2])
        self.assertEqual(cls["promoted"], [5])
        self.assertEqual(cls["repair"], [2, 5])

    def test_candidate_log_fields(self):
        frames = _frames_with({5: 80}, n=10)
        cand = oc.classify_isolated_frames(frames)["candidates"]
        self.assertEqual(len(cand), 1)
        c = cand[0]
        self.assertEqual(c["frame"], 5)
        self.assertEqual(c["d"], 20.0)
        self.assertEqual(c["span"], 0.0)
        self.assertEqual(c["span_ratio"], 0.0)
        self.assertEqual(c["phase"], 2)  # 5 % 3, within source
        self.assertEqual(c["tier"], "promoted")
        src = _src(oc)
        self.assertIn("[RAW-GLITCH-CAND]", src)
        self.assertIn("span_ratio={_c['span_ratio']}", src)
        self.assertIn("dominant_phase=", src)


class TestPhaseEstimation(unittest.TestCase):
    def test_dominant_phase_per_source(self):
        # candidates at 4,13,22 (phase 1) and 30 (phase 0),
        # spaced so base frames between them stay clean
        frames = _frames_with({4: 80, 13: 80, 22: 80, 30: 80},
                              n=36)
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["phase_counts"],
                         {"0": 1, "1": 3, "2": 0})
        self.assertEqual(cls["dominant_phase"], 1)

    def test_tie_no_dominant(self):
        frames = _frames_with({3: 80, 7: 80}, n=12)
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["dominant_phase"], None)

    def test_phase_prioritises_not_filters(self):
        # cap forces a choice: dominant-phase promoted wins,
        # but with budget both are kept (no absolute cut)
        frames = _frames_with({4: 80, 13: 80, 22: 80, 30: 80},
                              n=36)
        cls = oc.classify_isolated_frames(frames)
        selected, dropped = oc.select_glitch_repair([cls],
                                                    cap=2)
        self.assertEqual(dropped, 2)
        self.assertTrue(all(f % 3 == 1 for f in selected[0]))
        selected, dropped = oc.select_glitch_repair([cls],
                                                    cap=100)
        self.assertEqual(selected[0], [4, 13, 22, 30])
        self.assertEqual(dropped, 0)


class TestRepairCap(unittest.TestCase):
    def test_strong_always_kept_over_cap(self):
        frames = _frames_with({2: 10, 5: 10, 8: 80}, n=12)
        cls = oc.classify_isolated_frames(frames)
        selected, dropped = oc.select_glitch_repair([cls],
                                                    cap=1)
        self.assertEqual(selected[0], [2, 5])  # strong survive
        self.assertEqual(dropped, 1)           # promoted cut

    def test_tighter_span_wins_budget(self):
        a = oc.classify_isolated_frames(
            _frames_with({5: 80}, n=10))       # ratio 0
        frames = [bytes([100]) * 100, bytes([100]) * 100,
                  bytes([80]) * 100, bytes([102]) * 100,
                  bytes([102]) * 100]           # ratio 0.1
        b = oc.classify_isolated_frames(frames)
        selected, dropped = oc.select_glitch_repair([b, a],
                                                    cap=1)
        self.assertEqual(selected, [[], [5]])
        self.assertEqual(dropped, 1)

    def test_targets_and_nvenc_kept(self):
        self.assertEqual(oc.GLITCH_REPAIR_CAP, 100)
        self.assertEqual(oc.GLITCH_REPAIR_TIME_TARGET_S, 150.0)
        src = _src(oc)
        self.assertIn('"h264_nvenc", "-rc", "vbr", "-cq", "11"',
                      src)
        self.assertIn("dropped_by_cap", src)
        # cache key distinguishes same-count different sets
        self.assertIn("_glitchfixed_s{len(glitches)}_{_key}",
                      src)


class TestRecordOffsetExperiment(unittest.TestCase):
    def setUp(self):
        rf._record_offset_used = False
        self._env = dict(os.environ)
        os.environ.pop("MONTAGE_RECORD_OFFSET_MS", None)
        os.environ.pop("MONTAGE_RECORD_OFFSET_SHOT", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        rf._record_offset_used = False

    def test_default_off(self):
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-001"}), 0.0)

    def test_one_shot_only(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "25"
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-001"}), 0.025)
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-002"}), 0.0)

    def test_shot_selector(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "25"
        os.environ["MONTAGE_RECORD_OFFSET_SHOT"] = "shot-003"
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-001"}), 0.0)
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-003"}), 0.025)
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-003"}), 0.0)

    def test_invalid_and_clamp(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "abc"
        self.assertEqual(
            rf._record_offset_s({"shot_id": "s"}), 0.0)
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "999"
        self.assertEqual(
            rf._record_offset_s({"shot_id": "s"}), 0.05)

    def test_window_shift_wired(self):
        src = _src(rf)
        self.assertIn("[RECORD-OFFSET]", src)
        self.assertIn("start + _offset_s", src)
        self.assertIn("end + _offset_s", src)


if __name__ == "__main__":
    unittest.main()
