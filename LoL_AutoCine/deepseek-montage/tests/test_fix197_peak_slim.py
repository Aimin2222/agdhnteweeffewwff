"""fix197: slim effect-peak judge (measured on montage_45).

Current 448px sheet + ctx16384 + predict400 timed out 150s
isolated; slim 224px + ctx8192 + predict256 judged 3/3 in
9.4-17.6s.  Batch 3-shot judging agreed 0/3, rejected.
"""
import sys, unittest
from pathlib import Path
try:
    from montage_studio import effect_peak as ep
    _src = Path(ep.__file__)
except Exception:
    import importlib.util
    _src = (Path(__file__).resolve().parents[1]
            / "stage197" / "effect_peak.py")
    _spec = importlib.util.spec_from_file_location(
        "effect_peak197", _src)
    ep = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ep)

class Slim(unittest.TestCase):
    def test_beat_info_slim(self):
        out = ep._slim_beat_info({
            "kill_output_s": 3.5, "nearest_beat_delta_s": 0.1,
            "downbeats": [0.5 * i for i in range(160)],
            "peak_base_output_s": 0.0})
        self.assertEqual(out, {"kill_output_s": 3.5,
                               "nearest_beat_delta_s": 0.1})
    def test_slim_params_in_source(self):
        s = _src.read_text(encoding="utf-8")
        self.assertIn("width=224", s)
        self.assertIn("num_ctx=8192", s)
        self.assertIn("num_predict=256", s)
        self.assertNotIn("num_ctx=16384", s)

if __name__ == "__main__":
    unittest.main()
