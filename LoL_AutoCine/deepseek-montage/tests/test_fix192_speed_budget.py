"""fix192: peak-judge wait cut + critic max 2 rounds.

montage_44: peak judge ~2370s (6x240s timeouts), critic
3 render rounds.  A cut judge proceeds without emphasis,
never error-stops the clip.
"""
import sys, types, unittest
from pathlib import Path
try:
    from montage_studio import one_click as oc
    from montage_studio import effect_peak as ep
    from montage_studio import video_critic as vc
    _SRC = None
except Exception:
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _root = Path(__file__).resolve().parents[1] / "stage192"
    def _load(name, fn):
        spec = importlib.util.spec_from_file_location(name, _root / fn)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    oc = _load("one_click192", "one_click.py")
    ep = _load("effect_peak192", "effect_peak.py")
    vc = _load("video_critic192", "video_critic.py")
    _SRC = _root

class SpeedBudget(unittest.TestCase):
    def test_circuit_breaker_skips_without_error(self):
        shot = {"shot_id": "shot-009"}
        cfg = {"_peak_timeout_streak": [2]}
        oc._judge_effect_peak(shot, "none.mp4", cfg, {},
                              progress=lambda *a: None)
        self.assertEqual(shot["effect_peak"]["status"], "ai_failed")
        self.assertIn("circuit_breaker",
                      shot["effect_peak"]["error"])

    def test_timeout_budget_150_and_repetition_cut(self):
        import inspect
        src = inspect.getsource(ep.judge_shot)
        self.assertIn("MONTAGE_EFFECT_PEAK_TIMEOUT", src)
        self.assertIn("150", src)
        self.assertNotIn('"effect_peak_timeout", 240', src)
        src2 = inspect.getsource(vc._ask_vlm)
        self.assertIn("repetition early-cut", src2)

    def test_critic_round_cap_present(self):
        import inspect
        src = Path(inspect.getfile(oc)).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("fix192: critic max 2 render rounds", src)
        self.assertIn("min(max_rounds, 1)", src)

if __name__ == "__main__":
    unittest.main()
