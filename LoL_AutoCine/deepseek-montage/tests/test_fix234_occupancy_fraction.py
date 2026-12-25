"""fix234: montage_58 shot-010 occupancy 0.57."""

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



class Montage58Shot010Occupancy(unittest.TestCase):
    def test_fraction_057_normalised_and_warn(self):
        row=_row(subject_occupancy_target_pct=0.57)
        probs=_problems(row, shot=10)
        occ=[p for p in probs if "occupancy" in p]
        self.assertEqual(row["subject_occupancy_target_pct"],57.0)
        self.assertTrue(row["subject_occupancy_fraction_converted"])
        hard,warn=ad.classify_validation_problems(probs,current_shot=10)
        self.assertEqual([p for p in hard if "occupancy" in p],[])
        self.assertTrue(any("occupancy" in p for p in warn))

    def test_fraction_in_range_no_problem(self):
        row=_row(subject_occupancy_target_pct=0.18)
        probs=_problems(row, shot=10)
        self.assertEqual(row["subject_occupancy_target_pct"],18.0)
        self.assertEqual([p for p in probs if "occupancy" in p],[])

    def test_out_of_range_percent_warn_not_hard(self):
        probs=_problems(_row(subject_occupancy_target_pct=99),shot=10)
        hard,warn=ad.classify_validation_problems(probs,current_shot=10)
        self.assertEqual([p for p in hard if "occupancy" in p],[])

    def test_absent_underivable_still_hard(self):
        row=_row(); del row["subject_occupancy_target_pct"]
        row["camera_distance_mult"]=None
        probs=_problems(row,shot=10)
        hard,warn=ad.classify_validation_problems(probs,current_shot=10)
        self.assertTrue(any(p.endswith("subject_occupancy_target_pct") for p in hard))

if __name__=="__main__":
    unittest.main()
