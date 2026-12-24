"""fix205: window clamp, speed-curve mapping density,
duplicate-window audio dedup, leveling lift cap."""
import os
import unittest

try:
    from montage_studio import one_click as oc
except ImportError:  # VM stage run
    import importlib.util
    import sys
    import types
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    _p = os.path.join(os.path.dirname(__file__), "..", "stage",
                      "one_click.py")
    _spec = importlib.util.spec_from_file_location("one_click", _p)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)


def _segs(speed=0.55, dur=8.0):
    return [{"start": 0.0, "end": dur, "speed": speed}]


class TestFix205(unittest.TestCase):
    def test_leveling_lift_cap_3db(self):
        self.assertEqual(oc._leveling_gain_db(-50.0, -40.0), 3.0)
        self.assertEqual(oc._leveling_gain_db(-30.0, -40.0), -6.0)

    def test_dedup_same_kill_twice(self):
        w1 = [{"kind": "bed_1x", "src_start": 0.0, "src_end": 7.769,
               "out_start": 0.0, "out_end": 7.769}]
        out1, dd1, used = oc._dedup_audio_windows(w1, 1079.137, [])
        self.assertEqual(dd1, 0.0)
        w2 = [{"kind": "bed_1x", "src_start": 0.0, "src_end": 8.582,
               "out_start": 0.0, "out_end": 8.582}]
        out2, dd2, used = oc._dedup_audio_windows(
            w2, 1083.693, used)
        self.assertAlmostEqual(dd2, 3.213, places=2)
        self.assertTrue(out2)
        self.assertAlmostEqual(out2[0]["src_start"], 3.213, places=2)

    def test_window_clamp_and_outside_count(self):
        shot = {"start": 100.0, "end": 106.0,
                "anchor_time": 103.0}
        anchors = [{"t": 1.0, "boundary": 0.8, "kind": "onset"},
                   {"t": 7.5, "boundary": 7.3, "kind": "onset"}]
        windows, info = oc._game_audio_bed_window(
            shot, 8.0, 10.9, _segs(0.55, 8.0), anchors=anchors)
        self.assertTrue(windows)
        self.assertEqual(info["outside_window_events"], 1)
        self.assertTrue(all(w["src_end"] <= 6.0 + 1e-9
                            for w in windows))

    def test_mapping_bounds_edge_drift(self):
        shot = {"start": 0.0, "end": 8.0, "anchor_time": 4.0}
        anchors = [{"t": 0.5, "boundary": 0.3, "kind": "onset"}]
        windows, info = oc._game_audio_bed_window(
            shot, 8.0, 14.545, _segs(0.55, 8.0), anchors=anchors)
        self.assertTrue(windows)
        self.assertLessEqual(
            info["drift"]["chunk_edge_max_abs_ms"], 120.0)
        kill = [w for w in windows
                if w.get("anchor_kind") == "kill"]
        self.assertTrue(kill)
        self.assertAlmostEqual(kill[0]["anchor_out"],
                               4.0 / 0.55, places=2)

    def test_mapping_switch_off_restores_chunked(self):
        os.environ["MONTAGE_GAME_AUDIO_MAPPING"] = "0"
        try:
            shot = {"start": 0.0, "end": 8.0, "anchor_time": 4.0}
            anchors = [{"t": 0.5, "boundary": 0.3,
                        "kind": "onset"}]
            windows, info = oc._game_audio_bed_window(
                shot, 8.0, 14.545, _segs(0.55, 8.0),
                anchors=anchors)
            self.assertTrue(windows)
            self.assertGreater(
                info["drift"]["chunk_edge_max_abs_ms"], 120.0)
        finally:
            del os.environ["MONTAGE_GAME_AUDIO_MAPPING"]

    def test_fallback_bed_window_clamped_lengths_match(self):
        shot = {"start": 100.0, "end": 106.0,
                "anchor_time": 103.0}
        windows, info = oc._game_audio_bed_window(
            shot, 8.0, 10.9, _segs(1.0, 8.0), anchors=[])
        self.assertTrue(windows)
        for w in windows:
            self.assertAlmostEqual(
                w["out_end"] - w["out_start"],
                w["src_end"] - w["src_start"], places=2)
            self.assertLessEqual(w["src_end"], 6.0 + 1e-9)


if __name__ == "__main__":
    unittest.main()
