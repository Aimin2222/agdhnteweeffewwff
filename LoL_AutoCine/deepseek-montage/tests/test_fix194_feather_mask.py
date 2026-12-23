"""fix194: feathered mask for centre-square techniques.

montage_44: fx_skill_color_wash / fx_background_desat
hard rectangle x595 y216 w730 h670, saturation step
+0.048 at edge.  40px spatial feather, static mask.
"""
import sys, types, unittest
from pathlib import Path
try:
    from montage_studio import one_click as oc
except Exception:
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = (Path(__file__).resolve().parents[1]
            / "stage194" / "one_click.py")
    _spec = importlib.util.spec_from_file_location(
        "one_click194", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

class Feather(unittest.TestCase):
    def _shot(self, tech):
        return {"ai_techniques": [tech],
                "ai_skillshot_color": "cyan",
                "ai_skillshot_emphasis": 0.6,
                "ai_skillshot_timing": "pre_kill"}

    def test_color_wash_feathered(self):
        out = oc._technique127_filters(
            self._shot("fx_skill_color_wash"), 3.5)
        self.assertTrue(out)
        self.assertIn("geq=", out[0])
        self.assertIn("/40", out[0])

    def test_background_desat_feathered(self):
        out = oc._technique127_filters(
            self._shot("fx_background_desat"), 3.5)
        self.assertTrue(out)
        self.assertIn("geq=", out[0])
        self.assertIn("/40", out[0])

    def test_other_roi_technique_unchanged(self):
        out = oc._technique127_filters(
            self._shot("fx_skill_outline"), 3.5)
        self.assertTrue(out)
        self.assertNotIn("geq=", out[0])

if __name__ == "__main__":
    unittest.main()
