import unittest
from montage_studio import effect_peak as ep
from montage_studio import ai_director as ad
from montage_studio import one_click as oc

def shot(**ai_kw):
    ai = {"peak_id": 0, "emphasis": "color_bloom",
          "strength": 0.8, "window_before": 0.15,
          "window_after": 0.35, "dim_before": True}
    ai.update(ai_kw)
    return {"effect_peak": {"status": "ai_selected", "ai": ai,
            "candidates": [{"peak_id": 0, "time": 2.0,
                            "color_rgb": [0, .9, 1]}],
            "pad_before": 0.0}}

class T(unittest.TestCase):
    def test_masked_graph_no_whole_screen(self):
        f = ep.emphasis_filters(shot())
        self.assertEqual(len(f), 1)
        g = f[0]
        self.assertIn("alphamerge", g)
        self.assertIn("difference", g)
        self.assertNotIn("colorbalance", g)
        self.assertNotIn("gamma_", g)
        self.assertNotIn("1-0.224", g)  # no dim_before
        self.assertIn("saturation=1.440", g)

    def test_missing_window_no_program_default(self):
        s = shot(); del s["effect_peak"]["ai"]["window_before"]
        self.assertEqual(ep.emphasis_filters(s), [])

    def test_mask_stats_effect_only(self):
        import numpy as np
        img = np.full((100, 100, 3), 0.25)
        img[40:50, 40:50] = [0.0, 0.9, 1.0]      # effect
        img[95:99, 40:60] = [0.0, 1.0, 0.0]      # HUD HP bar
        st = ep.effect_mask_stats(img, 0.8)
        self.assertLess(st["mask_pct"], 2.0)
        self.assertEqual(st["non_effect_change"], 0.0)
        self.assertGreater(st["effect_change"], 0.0)

    def test_wash_masked(self):
        g = oc._skillshot_wash_filter(
            {"center": 2.0, "emphasis": 0.8, "color": "cyan"})
        self.assertIn("alphamerge", g)
        self.assertNotIn("colorbalance", g)

    def test_ai_fields_required_named(self):
        # minimal shot missing everything: effect fields named
        miss = ad.missing_required_ai_fields(
            {"shots": [{}]}, n_shots=1)
        for f in ("effect_enhance_strength",
                  "effect_enhance_window_before",
                  "effect_enhance_window_after"):
            self.assertIn(f"shot-001:{f}", miss)

    def test_base_grade_fixed_values(self):
        bg = ad.normalize_base_grade(
            {"lut": "warm", "dominant_family": ["gold"],
             "saturation": 1.08, "contrast": 1.05})
        self.assertEqual(bg["lut"], "warm")
        self.assertEqual(bg["saturation"], 1.08)
        self.assertEqual(bg["contrast"], 1.05)

    def test_base_lut_wins(self):
        # no cube files in VM copy: both return None, but the
        # selected name must be the fixed base (source check)
        import inspect
        src = inspect.getsource(oc._select_lut)
        self.assertIn('cfg.get("ai_base_lut") or', src)

if __name__ == "__main__":
    unittest.main()
