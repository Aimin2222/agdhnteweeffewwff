"""fix213 speed/logging (Aimin 2026-12-24 23:14 JST)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


class TestBalanceCap(unittest.TestCase):
    def test_bgm_cut_beyond_32_reaches_target(self):
        # montage_51: cap32 achieved -2.22 vs target -1.75ish
        out = oc._game_balance(-46.02, -8.0, 0.9, 0.55)
        self.assertGreater(out["bgm_cut_db"], 32.0)
        self.assertLessEqual(out["bgm_cut_db"], 40.0)
        self.assertGreaterEqual(out["achieved_offset_db"], -2.0)
        self.assertLessEqual(out["achieved_offset_db"], -1.5)
        self.assertFalse(out["bgm_cut_cap_hit"])
        self.assertLessEqual(out["game_extra_gain_db"], 0.0)

    def test_cap_hit_logged(self):
        out = oc._game_balance(-60.0, -10.0, 0.9, 0.55)
        self.assertEqual(out["bgm_cut_db"], 40.0)
        self.assertTrue(out["bgm_cut_cap_hit"])


class TestIdentityAndLogs(unittest.TestCase):
    def test_xfade_identity_stable_and_sensitive(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.mp4"
            p.write_bytes(b"x" * 100)
            r = [(str(p), 5.0)]
            i1 = oc._xfade_identity(r, [("cut", 0.0)], [None], {})
            i2 = oc._xfade_identity(r, [("cut", 0.0)], [None], {})
            i3 = oc._xfade_identity(r, [("xfade", 0.3)], [None], {})
            i4 = oc._xfade_identity(r, [("cut", 0.0)],
                                    [{"sat": 0.1}], {})
            self.assertEqual(i1, i2)
            self.assertNotEqual(i1, i3)
            self.assertNotEqual(i1, i4)

    def test_cache_hit_rate(self):
        self.assertEqual(oc._cache_hit_rate(3, 6), 0.5)
        self.assertIsNone(oc._cache_hit_rate(0, 0))

    def test_stage_summary(self):
        s = oc._stage_timing_summary(
            {"ai_master": 422.84, "render": 449.59,
             "total": 1518.19, "junk": 1})
        self.assertIn("ai_master=422.84", s)
        self.assertIn("total=1518.19", s)
        self.assertNotIn("junk", s)


class TestCorrectionChecklist(unittest.TestCase):
    def test_checklist_present_no_completion(self):
        p = ad._correction_prompt("BASE", ["shot-001.techniques"])
        self.assertIn("CHECKLIST", p)
        self.assertIn("shot-001.techniques", p)
        self.assertIn("complete JSON", p)


class TestLoggingFixes(unittest.TestCase):
    def test_cam_yaw_always_logged_source(self):
        src = Path(oc.__file__).read_text(encoding="utf-8")
        self.assertIn("ai_base_yaw_missing_or_non_numeric", src)
        self.assertIn("[STAGE-TIMING]", src)
        self.assertIn("[CACHE] xfade_grade identity hit", src)

    def test_stream_latency_error_source(self):
        from montage_studio import game_audio as ga
        src = Path(ga.__file__).read_text(encoding="utf-8")
        self.assertIn("stream_latency_error", src)


if __name__ == "__main__":
    unittest.main()
