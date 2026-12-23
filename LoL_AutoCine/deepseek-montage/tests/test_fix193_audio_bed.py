"""fix193: full-shot 1x game-audio bed anchored at kill.

Aimin: event windows entered like a humming swell; no
fades on game audio; play the scene's sound at 1x, slow
and fast alike, kill sound exact, drift stated in ms.
Bed only (already contains kill sound, no double track).
"""
import sys, types, unittest
from pathlib import Path
try:
    from montage_studio import one_click as oc
except Exception:
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = (Path(__file__).resolve().parents[1]
            / "stage193" / "one_click.py")
    _spec = importlib.util.spec_from_file_location(
        "one_click193", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

def _shot(kill=3.5):
    return {"start": 100.0, "kill_time": 100.0 + kill,
            "group_kill_times": []}

class Bed(unittest.TestCase):
    def test_slow_bed_starts_later_kill_exact_no_fade(self):
        # 5.2s source slowed to 0.71 -> slot 7.32s
        segs = [{"start": 0.0, "end": 5.2, "speed": 0.71}]
        slot = 5.2 / 0.71
        wins, info = oc._game_audio_bed_window(
            _shot(), 5.2, slot, segs)
        self.assertEqual(len(wins), 1)
        w = wins[0]
        self.assertEqual(w["kind"], "bed_1x")
        self.assertEqual(w["fade_in"], 0.0)
        self.assertEqual(w["fade_out"], 0.0)
        # kill sample lands on output kill frame
        self.assertAlmostEqual(
            w["out_start"] + (w["anchor_src"] - w["src_start"]),
            w["anchor_out"], places=3)
        self.assertGreater(w["out_start"], 0.0)  # starts later
        self.assertEqual(info["drift"]["kill_ms"], 0.0)
        graph = oc._anchored_window_graph(wins, slot)
        self.assertNotIn("afade", graph)
        self.assertNotIn("atempo", graph)

    def test_fast_bed_trimmed_drift_reported(self):
        segs = [{"start": 0.0, "end": 5.2, "speed": 1.07}]
        slot = 5.2 / 1.07
        wins, info = oc._game_audio_bed_window(
            _shot(), 5.2, slot, segs)
        w = wins[0]
        self.assertLessEqual(w["out_end"], slot + 0.001)
        self.assertGreaterEqual(w["out_start"], 0.0)
        # edge drift is real and stated, not hidden
        self.assertGreater(abs(info["drift"]["bed_end_ms"]), 50)

    def test_missing_anchor_falls_back(self):
        wins, info = oc._game_audio_bed_window(
            {"start": 0.0}, 5.2, 5.2,
            [{"start": 0.0, "end": 5.2, "speed": 1.0}])
        self.assertEqual(wins, [])
        self.assertEqual(info["fallback"], "kill_anchor_missing")

if __name__ == "__main__":
    unittest.main()
