"""fix222: call triggers, camera caps, wiring, degraded."""
import unittest
from montage_studio import ai_director as ad
from montage_studio import camera_presets as cp
from montage_studio import effect_peak as ep
from montage_studio import one_click as oc
from montage_studio import replay_film as rf


class CallTriggerTests(unittest.TestCase):
    def test_severe_only_justifies_best_of_2(self):
        self.assertEqual(
            ad.severe_diversity_violations(
                ["same_preset_effect:x", "band_3inrow"]),
            [])
        self.assertEqual(
            ad.severe_diversity_violations(
                ["technique_conflict:a+b",
                 "energy_misalignment:x"]),
            ["technique_conflict:a+b",
             "energy_misalignment:x"])

    def test_camera_gate_cap_3(self):
        import inspect
        src = inspect.getsource(ad.ask_ai_master_plan) \
            if hasattr(ad, "ask_ai_master_plan") else ""
        if not src:
            import pathlib
            src = pathlib.Path(ad.__file__).read_text(
                encoding="utf-8", errors="ignore")
        self.assertIn("_gate_offending[:3]", src)
        self.assertNotIn("_gate_offending[:8]", src)


class CameraCapTests(unittest.TestCase):
    def test_rate_caps_relaxed_single_source(self):
        self.assertEqual(cp.YAW_RATE_MAX, 12.0)
        self.assertEqual(rf.YAW_RATE_MAX, cp.YAW_RATE_MAX)
        self.assertEqual(rf.PITCH_RATE_MAX,
                         cp.PITCH_RATE_MAX)
        keys = [{"t": i * 0.05, "yaw": i * 0.5,
                 "pitch": 40.0, "dist": 1500.0}
                for i in range(41)]  # 10deg/s orbit
        out = cp.apply_rate_limits(keys)
        self.assertGreater(out[-1]["yaw"], 15.0)

    def test_min_height_and_close_up_floor(self):
        self.assertEqual(rf.MIN_CAMERA_HEIGHT, 650.0)
        self.assertLess(
            rf.two_shot_distance(600.0, 0.0, close_up=True),
            rf.two_shot_distance(600.0, 0.0))
        self.assertGreaterEqual(
            rf.two_shot_distance(600.0, 950.0), 1600.0)

    def test_target_focus_weight_reaches_film(self):
        f = rf.two_shot_focus((0, 0, 0), (1000, 0, 0),
                              "midpoint", victim_weight=0.9)
        self.assertAlmostEqual(f[0], 900.0)


class WiringTests(unittest.TestCase):
    def _shot(self, **kw):
        s = {"ai_skillshot_emphasis": 0.9,
             "ai_skillshot_timing": "kill",
             "ai_skillshot_color": "cyan"}
        s.update(kw)
        return s

    def test_effect_enhance_strength_authority(self):
        fx = oc._skillshot_fx(
            self._shot(ai_effect_enhance_strength=0.0),
            3.0, cfg={})
        self.assertIsNone(oc._skillshot_wash_filter(fx))
        fx = oc._skillshot_fx(
            self._shot(ai_effect_enhance_strength=1.0,
                       ai_effect_enhance_window_before=0.4,
                       ai_effect_enhance_window_after=0.6),
            3.0, cfg={})
        g = oc._skillshot_wash_filter(fx)
        self.assertIn("saturation=1.450", g)
        self.assertIn("fade=t=in:st=2.600:d=0.400", g)
        self.assertIn("fade=t=out:st=3.000:d=0.600", g)

    def test_effect_enhance_fires_without_emphasis(self):
        fx = oc._skillshot_fx(
            self._shot(ai_skillshot_emphasis=0.0,
                       ai_effect_enhance_strength=0.8),
            3.0, cfg={})
        self.assertIsNotNone(fx)
        self.assertIsNotNone(oc._skillshot_wash_filter(fx))

    def test_cinema_fraction_reflected(self):
        self.assertAlmostEqual(
            oc._cinema_bar222(
                {"ai_cinema_bar_fraction": 0.03}), 0.03)
        self.assertAlmostEqual(
            oc._cinema_bar222({}), 65.0 / 1080.0, places=6)

    def test_technique_and_occupancy_from_to(self):
        shot = {"ai_camera_distance_mult": 1.35,
                "ai_camera_pitch_deg": 55.0}
        ad._apply_technique_field_effects(
            shot, ["low_angle"], {})
        self.assertTrue(
            shot["ai_technique_field_changes"])
        ch = [c for c in shot["ai_technique_field_changes"]
              if c["field"] == "ai_camera_pitch_deg"][0]
        self.assertEqual(ch["field"],
                         "ai_camera_pitch_deg")
        self.assertEqual(ch["from"], 55.0)


class DegradedBeatTests(unittest.TestCase):
    def test_degraded_explicit_log(self):
        logs = []
        oc._degraded222("mix_failed", "boom", logs.append)
        self.assertIn("[DEGRADED] mix_failed", logs[0])

    def test_beat_snap_only_when_ai_chose(self):
        shot = {"ai_skillshot_emphasis": 0.9,
                "ai_skillshot_timing": "kill",
                "output_start": 10.0,
                "ai_beat_effect": "none"}
        c, _, _ = oc._skillshot_pulse(
            shot, 3.0,
            cfg={"_beat_period": 0.3, "_beat_first": 0.1})
        self.assertAlmostEqual(c, 3.0)
        shot["ai_beat_effect"] = "pulse"
        c, _, _ = oc._skillshot_pulse(
            shot, 3.0,
            cfg={"_beat_period": 0.3, "_beat_first": 0.1})
        self.assertAlmostEqual(c, 0.1 + 43 * 0.3 - 10.0)

    def test_beat_index_out_of_range_recorded(self):
        shot = {"shot_id": "shot-001",
                "ai_skillshot_emphasis": 0.9,
                "ai_skillshot_timing": "kill",
                "output_start": 10.0,
                "ai_beat_index": 999,
                "ai_beat_effect": "none"}
        oc._skillshot_pulse(
            shot, 3.0,
            cfg={"_beat_period": 0.3, "_beat_first": 0.1})
        self.assertIn("ai_beat_index_out_of_range", shot)

    def test_apply_ai_director_no_nameerror(self):
        import inspect
        src = inspect.getsource(ad.apply_ai_director)
        self.assertNotIn("_orig_indices", src)


if __name__ == "__main__":
    unittest.main()
