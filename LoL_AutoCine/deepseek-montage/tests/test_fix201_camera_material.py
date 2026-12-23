import pathlib, re, sys, unittest
import importlib.util
_stage = pathlib.Path(__file__).resolve().parents[1] / "stage" / "ai_director.py"
if _stage.exists():
    _spec = importlib.util.spec_from_file_location("ai_director", _stage)
    mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(mod)
else:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from montage_studio import ai_director as mod


def _imp(txt):
    return float(re.search(r"フィナーレ重要度=([0-9.]+)", txt).group(1))


class TestFix201(unittest.TestCase):
    def test_material(self):
        t = mod.camera_direction_material(
            {"position": {"x": 13000, "y": 2000}, "skillshot": True,
             "multi_kill_count": 2}, 8, 9,
            {"group_kill_positions": [0, 1]}, {"energy_at": 0.9},
            prev_kill={"position": {"x": 11000, "y": 2500}})
        self.assertIn("ボット側", t)
        for deg in ("0度", "45度", "90度", "135度", "180度",
                    "-135度", "-90度", "-45度"):
            self.assertIn(deg, t)
        self.assertIn("フィナーレ", t)
        self.assertIn("強制なし", t)
        t3 = mod.camera_direction_material({}, 0, 9, None, None)
        self.assertIn("未取得", t3)
        self.assertIn("推定不可", t3)
        self.assertGreater(_imp(t), _imp(t3))


if __name__ == "__main__":
    unittest.main()
