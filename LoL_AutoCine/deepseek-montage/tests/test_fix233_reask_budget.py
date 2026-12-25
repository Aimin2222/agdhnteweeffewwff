"""fix233: montage_58 shot-006 re-ask bloat + ease_in.

58 attempt2 died after 437.95s at shot-006:
attempt0 hard=[viewpoint_sequence, push_in_*,
merihari_profile:None], attempt1 hard only
[push_in_curve:ease_in] (correction prompt 16058 chars /
6069 est. tokens, budget 5000), attempt2 hard=
[camera_preset, camera_keyframes, push_in_curve:ease_in,
zoom_type:None, zoom_endpoint_timing:None,
zoom_peak_pct] (15288 chars / 5904 tokens).
Root causes: ease_in is the accelerate shape (u^2) and
the easing vocabulary of camera_keyframes, rejected for
vocabulary only; the correction re-ask resent the whole
shot prompt over budget and the answer degraded,
dropping required fields each attempt.
"""
import unittest

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _row(**kw):
    r = {
        "shot_id": "shot-006",
        "tier": "medium", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 1.1,
        "camera_yaw_offset_deg": 0, "camera_base_yaw_deg": 0,
        "camera_pitch_deg": 42,
        "camera_track_target": "protagonist",
        "target_focus": {"killer": 0.7, "victim": 0.3},
        "target_focus_fallback": ["killer_only", "victim_only"],
        "punch_strength": 0.1, "transition_in": "cut",
        "speed_ramp_fast": 1.08, "speed_ramp_slow": 0.6,
        "skillshot_color": "gold", "skillshot_emphasis": 0.7,
        "effect_enhance_strength": 0.7,
        "effect_enhance_window_before": 0.15,
        "effect_enhance_window_after": 0.35,
        "skillshot_timing": "kill", "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16,
        "shake": 0.0, "shake_intensity": "weak",
        "flash_brightness": 0.0, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "zoom_punch", "beat_effect": "none",
        "camera_mode": "preset",
        "camera_keyframes": [
            {"beat_offset": 0, "yaw": 0, "pitch": 52,
             "dist": 2100, "easing": "smoothstep"},
            {"beat_offset": 8, "yaw": 20, "pitch": 30,
             "dist": 1500, "easing": "ease_in_out"}],
        "motion_blur": "low", "distance_band": "mid",
        "pitch_band": "mid", "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_skill_color_wash"],
        "neg": [],
        "camera_kill_moment": {
            "primary_technique": "cam_push_in_fast",
            "secondary_technique": None,
            "intensity": "medium", "timing": "at"},
        "subject_occupancy_target_pct": 10,
        "emphasis_primary": "push_in",
        "dominant_color": "gold",
        "transition_mask": "dark_mask",
        "transition_mask_seconds": 0.25,
        "transition_mask_strength": 0.6,
        "zoom_type": "approach_push",
        "zoom_endpoint_timing": "kill",
        "zoom_endpoint_offset_s": 0.0, "zoom_peak_pct": 14,
        "merihari_profile": "static_push_hold",
        "merihari_hold_before_s": 0.5,
        "merihari_push_seconds": 0.5,
        "merihari_hold_after_s": 0.4,
        "merihari_pull_seconds": 0.8,
        "merihari_strength": 0.7,
        "push_in_rate_pct_per_s": 25,
        "push_in_duration_s": 1.8,
        "push_in_curve": "accelerate",
        "pull_back_after_push": True, "reason": "test",
    }
    r.update(kw)
    return r


def _problems(row, shot=6):
    return ad.relabel_shot_problems(
        ad.missing_required_ai_fields(
            {"shots": [row]}, 1,
            allow_derived_camera_kill_moment=True), shot)


class Montage58Shot006(unittest.TestCase):
    def test_attempt1_ease_in_is_valid(self):
        # The only attempt1 problem no longer exists.
        probs = _problems(_row(push_in_curve="ease_in"))
        self.assertEqual(
            [p for p in probs if "push_in" in p], [])
        self.assertIn("ease_in", ad.VALID_PUSH_CURVES)
        profile = ad.clamp_push_profile(
            _row(push_in_curve="ease_in"))
        self.assertEqual(profile["push_in_curve"], "ease_in")
        self.assertNotIn(
            "push_in_curve", profile["_derived_fields"])

    def test_easing_vocabulary_curves_execute(self):
        def expr(curve):
            shot = {"shot_id": "shot-006", "ai_punch": 0.1,
                    "ai_push_in_rate_pct_per_s": 25,
                    "ai_push_in_duration_s": 1.8,
                    "ai_push_in_curve": curve,
                    "ai_pull_back_after_push": True,
                    "ai_merihari_dropped_incomplete": True}
            return oc._build_zoom_expr(
                shot, 3.0, 5.0, 60, {"ai_required": True})
        # ease_in == accelerate shape; ease_out distinct.
        self.assertEqual(expr("ease_in"), expr("accelerate"))
        self.assertNotEqual(expr("ease_out"), expr("ease_in"))
        self.assertEqual(
            expr("smoothstep"), expr("ease_in_out"))
        for curve in ("ease_out", "smoothstep"):
            self.assertEqual(
                [p for p in _problems(
                    _row(push_in_curve=curve))
                 if "push_in_curve" in p], [])

    def test_attempt0_only_push_in_hard(self):
        hard, warn = ad.classify_validation_problems([
            "shot-006:viewpoint_sequence",
            "shot-006:push_in_rate_pct_per_s",
            "shot-006:push_in_duration_s",
            "shot-006:merihari_profile:None"],
            current_shot=6)
        self.assertEqual(hard, [
            "shot-006:push_in_rate_pct_per_s",
            "shot-006:push_in_duration_s"])
        self.assertEqual(warn, [
            "shot-006:viewpoint_sequence",
            "shot-006:merihari_profile:None"])

    def test_attempt2_only_camera_preset_hard(self):
        # Generated problems for the attempt2 shape: the
        # ease_in problem is gone, executable absences
        # warn, camera_preset alone stays hard.
        row = _row(camera_mode="free",
                   camera_keyframes=None,
                   push_in_curve="ease_in",
                   zoom_type=None,
                   zoom_endpoint_timing=None)
        del row["camera_preset"]
        del row["zoom_peak_pct"]
        hard, warn = ad.classify_validation_problems(
            _problems(row), current_shot=6)
        self.assertEqual(hard, ["shot-006:camera_preset"])
        for field in ("camera_keyframes", "zoom_type",
                      "zoom_endpoint_timing", "zoom_peak_pct"):
            self.assertTrue(
                any(field in p for p in warn), (field, warn))


class CorrectionReaskBudget(unittest.TestCase):
    def _shot_prompt(self):
        gp = {"kill_order": list(range(10)),
              "edit_plan": [{}] * 10, "mood": "x",
              "neg_profile": [],
              "dominant_color_plan": ["cyan"] * 10}
        kills = [{"time": 10 + i * 10, "skillshot": True,
                  "killer": "A", "victim": "B"}
                 for i in range(10)]
        prev = [{
            "camera_preset": "orbit_left",
            "viewpoint_sequence": ["wide_establish", "push_in"],
            "kill_effect": "flash",
            "skillshot_color": "cyan", "tier": "hot",
            "techniques": ["cam_push_in_fast", "skill_glow"],
            "speed_ramp_fast": 1.08, "speed_ramp_slow": 0.6,
            "distance_band": "mid", "pitch_band": "mid",
        } for _ in range(5)]
        return ad.build_shot_prompt(gp, kills, 5, prev)

    def test_correction_within_budget_schema_kept(self):
        prompt = self._shot_prompt()
        # Base prompt itself is over the 5000 budget; the
        # old correction resent it whole (6069 measured).
        self.assertGreater(ad.estimate_tokens(prompt), 5000)
        probs = ["shot-006:push_in_curve:ease_in",
                 "shot-006:camera_preset"]
        corr = ad.correction_reask_prompt(
            prompt, probs, attempt=1,
            extra="多様性" * 3000)
        self.assertLessEqual(
            ad.estimate_tokens(corr), 5000)
        self.assertLess(len(corr), len(prompt))
        for field in ("camera_preset", "push_in_curve",
                      "zoom_type", "merihari_profile",
                      "camera_keyframes", "techniques"):
            self.assertIn(field, corr)
        # Concrete valid values, not just the field name.
        self.assertIn(
            "accelerate|ease_in|ease_out|ease_in_out|"
            "smoothstep|linear", corr)
        # Catalog detail dropped from the correction.
        self.assertNotIn("技術カタログ系統別", corr)
        self.assertIn("attempt=1", corr)
        self.assertIn("shot-006:camera_preset", corr)

    def test_techniques_problem_id_only_within_budget(self):
        prompt = self._shot_prompt()
        corr = ad.correction_reask_prompt(
            prompt, ["shot-006:techniques"], attempt=2)
        self.assertLessEqual(
            ad.estimate_tokens(corr), 5000)
        self.assertIn("cam_push_in_fast", corr)
        self.assertNotIn("技術カタログ系統別", corr)

    def test_shortened_reask_concrete_values(self):
        prompt = self._shot_prompt()
        short = ad.shortened_reask_prompt(
            prompt, ["shot-006:push_in_curve:None"],
            attempt=3)
        self.assertLessEqual(
            ad.estimate_tokens(short), 5000)
        self.assertIn("ease_in", short)
        self.assertIn('"camera_preset":', short)


class WarnAcceptExecution(unittest.TestCase):
    def _apply(self, row):
        plan = {"shots": [{"shot_id": "shot-006"}]}
        ad._validate_and_apply(plan, {"shots": [row]})
        return plan["shots"][0]

    def test_incomplete_zoom_mask_dropped_flagged(self):
        shot = self._apply(_row(
            transition_mask=None, zoom_type=None,
            zoom_endpoint_timing=None, zoom_peak_pct=None))
        self.assertTrue(
            shot["ai_transition_mask_dropped_incomplete"])
        self.assertTrue(
            shot["ai_merihari_dropped_incomplete"])
        self.assertNotIn("ai_zoom_type", shot)
        self.assertNotIn("ai_transition_mask", shot)
        # Render zoom expr runs (plain buildup), no raise.
        expr = oc._build_zoom_expr(
            shot, 3.0, 5.0, 60, {"ai_required": True})
        self.assertIn("clip(in/180,0,1)", expr)
        # Shot filters pass the ai_required gate too.
        cfg = dict(oc.DEFAULT_CONFIG, ai_required=True)
        filters = oc._build_shot_filters(shot, cfg, 2.0, 60)
        self.assertTrue(filters)

    def test_unflagged_missing_still_stops(self):
        # AI-required preserved: only the warn-accepted,
        # flagged drop executes without the envelope.
        with self.assertRaises(RuntimeError):
            oc._build_zoom_expr(
                {"shot_id": "shot-006", "ai_punch": 0.1},
                3.0, 5.0, 60, {"ai_required": True})

    def test_complete_fix218_copies_no_flags(self):
        shot = self._apply(_row())
        self.assertEqual(shot["ai_zoom_type"], "approach_push")
        self.assertEqual(
            shot["ai_transition_mask"], "dark_mask")
        self.assertNotIn(
            "ai_merihari_dropped_incomplete", shot)
        self.assertNotIn(
            "ai_transition_mask_dropped_incomplete", shot)

    def test_free_invalid_keyframes_preset_executes(self):
        shot = self._apply(_row(
            camera_mode="free", camera_keyframes=None))
        self.assertEqual(shot["ai_camera_mode"], "preset")
        self.assertEqual(shot["ai_camera_preset"], "push_in")
        self.assertTrue(
            shot["ai_camera_keyframes_dropped_invalid"])
        self.assertNotIn("ai_camera_keyframes", shot)

    def test_free_valid_keyframes_kept(self):
        shot = self._apply(_row(camera_mode="free"))
        self.assertEqual(shot["ai_camera_mode"], "free")
        self.assertEqual(len(shot["ai_camera_keyframes"]), 2)


if __name__ == "__main__":
    unittest.main()
