"""fix114: per-shot music context, viewpoint diversity retry,
skillshot emphasis/timing execution."""
import inspect
import unittest

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _analysis():
    # 90s song, energy rising to a climax around 60-75s.
    curve = []
    for i in range(180):
        t = i * 0.5
        curve.append(0.9 if 60 <= t < 75 else
                     0.25 if t < 35 else 0.55)
    return {"duration": 90.0, "bpm": 200.0,
            "beats": [round(i * 0.3, 3) for i in range(300)],
            "downbeats": [round(i * 1.2, 3) for i in range(75)],
            "energy_curve": curve}


def _global(n=13):
    return {"music_start": 32.32, "music_duration": 57.3,
            "kill_order": list(range(n)), "mood": "cinematic",
            "music_interpretation": {"climax_time": 82.0,
                                     "drop_time": 48.0},
            "edit_plan": [{"shot_duration_seconds": 57.3 / n,
                           "pre_kill_seconds": 3.0}
                          for _ in range(n)]}


class MusicContextTest(unittest.TestCase):
    def test_context_fields(self):
        ctx = ad.shot_music_context(_analysis(), _global(), 0, 13)
        self.assertEqual(ctx["rel_position"], 0.0)
        self.assertIn("intro", ctx["section"])
        self.assertEqual(ctx["remaining_shots"], 12)
        self.assertIsNotNone(ctx["energy"])
        self.assertTrue(ctx["downbeats_in_shot_s"])

    def test_climax_energy_higher_than_intro(self):
        a, g = _analysis(), _global()
        intro = ad.shot_music_context(a, g, 0, 13)
        # shot whose window covers ~65s absolute
        idx = int((65 - 32.32) / (57.3 / 13))
        climax = ad.shot_music_context(a, g, idx, 13)
        self.assertGreater(climax["energy"], intro["energy"])
        self.assertGreater(climax["rel_position"],
                           intro["rel_position"])

    def test_finale_section(self):
        ctx = ad.shot_music_context(_analysis(), _global(), 12, 13)
        self.assertIn("finale", ctx["section"])
        self.assertEqual(ctx["remaining_shots"], 0)

    def test_prompt_carries_music_context(self):
        kills = [{"time": 100.0 + i * 60, "skillshot": True,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"} for i in range(13)]
        prev = [{"camera_preset": "orbit_right",
                 "viewpoint_sequence": ["wide_establish",
                                        "push_in"],
                 "kill_effect": "zoom_punch",
                 "skillshot_color": "cyan", "tier": "hot",
                 "beat_effect": "both",
                 "camera_distance_mult": 1.1,
                 "skillshot_emphasis": 0.7,
                 "speed_ramp_fast": 1.05,
                 "speed_ramp_slow": 0.6}]
        prompt = ad.build_shot_prompt(
            _global(), kills, 1, prev, analysis=_analysis())
        self.assertIn("音楽文脈", prompt)
        self.assertIn("セクション=", prompt)
        self.assertIn("エネルギー=", prompt)
        self.assertIn("wide_establish->push_inx1", prompt)
        self.assertIn("skillshot_timing", prompt)
        self.assertIn("緩急", prompt)


class SkillshotTimingGateTest(unittest.TestCase):
    def _row(self, **kw):
        row = {
            "tier": "hot", "lut": "warm",
            "camera_preset": "orbit_right",
            "camera_distance_mult": 1.1,
            "camera_yaw_offset_deg": 0, "camera_pitch_deg": 45,
            "camera_track_target": "midpoint",
            "target_focus": {"killer": 0.6, "victim": 0.4},
            "target_focus_fallback": "raise",
            "punch_strength": 0.1, "transition_in": "fade",
            "speed_ramp_fast": 1.08, "speed_ramp_slow": 0.6,
            "skillshot_color": "cyan", "skillshot_emphasis": 0.9,
            "skillshot_timing": "kill",
            "saturation": 1.08, "contrast": 1.08,
            "bloom_opacity": 0.16, "shake": 0.5,
            "flash_brightness": 0.15,
            "cinema_bar_fraction": 0.06,
            "viewpoint_sequence": ["wide_establish", "push_in"],
            "kill_effect": "zoom_punch",
            "beat_effect": "both", "camera_mode": "preset",
            "motion_blur": "low"}
        row.update(kw)
        return row

    def test_timing_required(self):
        row = self._row()
        del row["skillshot_timing"]
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertIn("shot-001:skillshot_timing", missing)

    def test_timing_valid_passes(self):
        missing = ad.missing_required_ai_fields(
            {"shots": [self._row()]}, 1)
        self.assertEqual(missing, [])

    def test_cache_version_bumped(self):
        self.assertGreaterEqual(ad.CACHE_VERSION, 11)


class SkillshotPulseTest(unittest.TestCase):
    def test_pulse_timing_offsets(self):
        base = {"ai_skillshot_emphasis": 1.0}
        c, amp, ca = oc._skillshot_pulse(
            dict(base, ai_skillshot_timing="pre_kill"), 3.0)
        self.assertAlmostEqual(c, 2.65)
        self.assertAlmostEqual(amp, 0.45)
        self.assertEqual(ca, 8)
        c, _, _ = oc._skillshot_pulse(
            dict(base, ai_skillshot_timing="post_kill"), 3.0)
        self.assertAlmostEqual(c, 3.30)

    def test_pulse_absent_without_ai_fields(self):
        self.assertIsNone(oc._skillshot_pulse({}, 3.0))
        self.assertIsNone(oc._skillshot_pulse(
            {"ai_skillshot_emphasis": 0.9}, 3.0))

    def test_render_uses_pulse(self):
        src = inspect.getsource(oc._render_shot_base)
        self.assertIn("_skillshot_pulse", src)
        self.assertIn("ai_skillshot_timing", src)


class DiversityRetryTest(unittest.TestCase):
    def test_combo_retry_in_source(self):
        src = inspect.getsource(ad.ask_ai_master_plan)
        self.assertIn("_same_combo", src)
        self.assertIn("_combo_used >= 2", src)
        self.assertIn("ENERGY-ARC", src)


if __name__ == "__main__":
    unittest.main()
