"""fix169: beat-sync measurement report (measurement only)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import effect_peak as ep


def _shot(sid, out_start, pre, peak_time=None):
    shot = {"shot_id": sid, "output_start": out_start,
            "pre_kill_seconds": pre,
            "speed_ramp": {"segments": []}}
    if peak_time is not None:
        shot["effect_peak"] = {
            "status": "ai_selected", "pad_before": 0.5,
            "candidates": [{"peak_id": 1, "time": peak_time}],
            "ai": {"peak_id": 1}}
    return shot


class TestBeatSyncReport(unittest.TestCase):
    def test_kill_and_peak_offsets_signed_ms(self):
        shots = [_shot("shot-001", 0.0, 2.10, peak_time=1.30),
                 _shot("shot-002", 4.0, 2.00)]
        rep = ep.beat_sync_report(
            shots, beats=[0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 6.0],
            downbeats=[0.0, 2.0, 4.0, 6.0])
        self.assertEqual(rep["reference"], "downbeats")
        r1, r2 = rep["shots"]
        self.assertEqual(r1["kill_offset_ms"], 100.0)
        # peak src 1.30+0.5 pad = 1.80 -> nearest downbeat 2.0
        self.assertEqual(r1["peak_offset_ms"], -200.0)
        self.assertEqual(r2["kill_offset_ms"], 0.0)
        self.assertIsNone(r2["peak_offset_ms"])
        self.assertEqual(rep["kill"], {"count": 2,
                                       "mean_abs_ms": 50.0,
                                       "max_abs_ms": 100.0})
        self.assertEqual(rep["effect_peak"]["count"], 1)
        self.assertEqual(rep["effect_peak"]["max_abs_ms"],
                         200.0)

    def test_no_beats_and_speed_ramp_mapping(self):
        shot = _shot("shot-001", 10.0, 1.0, peak_time=0.5)
        shot["speed_ramp"] = {"segments": [
            {"start": 0.0, "end": 2.0, "speed": 0.5}]}
        rep = ep.beat_sync_report([shot], beats=[12.0, 13.0])
        # peak src 1.0 at 0.5x -> output 10+2.0=12.0
        self.assertEqual(rep["shots"][0]["peak_offset_ms"], 0.0)
        rep2 = ep.beat_sync_report([shot], beats=[])
        self.assertIsNone(rep2["shots"][0]["kill_offset_ms"])
        self.assertEqual(rep2["kill"]["count"], 0)

    def test_wiring_present(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "montage_studio" / "one_click.py"
               ).read_text(encoding="utf-8")
        self.assertIn("[BEAT_SYNC_REPORT]", src)
        self.assertIn('"beat_sync_report": plan.get(', src)


if __name__ == "__main__":
    unittest.main()
