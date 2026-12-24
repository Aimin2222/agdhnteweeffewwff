"""fix210 P0 regression tests (ChatGPT review R01-R15 subset)."""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import video_critic as vc
from montage_studio import stabilize209 as s209
from montage_studio import trajectory_stabilize as traj


def full_shot(**kw):
    row = {
        "shot_id": "shot-001", "tier": "hot", "lut": "sun",
        "camera_preset": "orbit_right",
        "camera_distance_mult": 1.2,
        "camera_yaw_offset_deg": 10,
        "camera_base_yaw_deg": 90,
        "camera_pitch_deg": 45,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.6, "victim": 0.4},
        "target_focus_fallback": "raise",
        "punch_strength": 0.12, "transition_in": "cut",
        "speed_ramp_slow": 0.6, "speed_ramp_fast": 1.08,
        "skillshot_color": "gold", "skillshot_timing": "kill",
        "skillshot_emphasis": 0.7,
        "saturation": 1.08, "contrast": 1.08,
        "bloom_opacity": 0.16, "shake": 0.8,
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["orbit_right"],
        "kill_effect": "flash", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "far", "pitch_band": "mid",
        "height_transition": "none",
        "capture_passes": [{"preset": "orbit_right",
                            "distance_band": "far",
                            "pitch_band": "mid"}],
        "techniques": ["orbit_right", "lut_sun"],
        "subject_occupancy_target_pct": 10.0,
        "emphasis_primary": "push_in",
        "dominant_color": "gold",
        "push_in_rate_pct_per_s": 25.0,
        "push_in_duration_s": 1.8,
        "push_in_curve": "accelerate",
        "pull_back_after_push": True,
        "camera_kill_moment": {
            "primary_technique": "cam_hold_still",
            "secondary_technique": None,
            "intensity": "medium", "timing": "at"},
    }
    row.update(kw)
    return row


class TestNoCompletion(unittest.TestCase):
    def test_full_shot_passes(self):
        self.assertEqual(
            ad.missing_required_ai_fields(
                {"shots": [full_shot()]}, 1), [])

    def test_missing_camera_named_not_filled(self):  # R01/R02
        for field in ("camera_base_yaw_deg", "camera_pitch_deg",
                      "camera_distance_mult", "camera_preset"):
            row = full_shot()
            del row[field]
            if field == "camera_preset":
                row["viewpoint_sequence"] = ["orbit_right"]
                # preset restated from viewpoint is same-meaning;
                # remove that too for the missing case
                del row["viewpoint_sequence"]
                del row["capture_passes"]
            fixed, _ = ad.reconcile_shot_candidate(row)
            self.assertNotIn(field, fixed, field)
            missing = ad.missing_required_ai_fields(
                {"shots": [fixed]}, 1)
            self.assertTrue(
                any(field in m for m in missing),
                (field, missing))

    def test_missing_techniques_not_refilled(self):  # R03
        row = full_shot(techniques=["orbit_right"])
        fixed, actions = ad.reconcile_shot_candidate(row)
        self.assertEqual(fixed["techniques"], ["orbit_right"])
        self.assertFalse(any("refill" in a for a in actions))
        missing = ad.missing_required_ai_fields(
            {"shots": [fixed]}, 1)
        self.assertTrue(any("techniques" in m for m in missing))

    def test_missing_focus_fallback_not_filled(self):
        row = full_shot()
        del row["target_focus"]
        del row["target_focus_fallback"]
        fixed, _ = ad.reconcile_shot_candidate(row)
        self.assertNotIn("target_focus", fixed)
        self.assertNotIn("target_focus_fallback", fixed)

    def test_unknown_technique_named_not_dropped(self):
        row = full_shot(
            techniques=["orbit_right", "no_such_technique"])
        fixed, _ = ad.reconcile_shot_candidate(row)
        self.assertIn("no_such_technique", fixed["techniques"])
        missing = ad.missing_required_ai_fields(
            {"shots": [fixed]}, 1)
        self.assertTrue(any("techniques_unknown" in m
                            for m in missing))


class TestAudioP0(unittest.TestCase):
    def test_ducking_fade_techniques_excluded(self):  # R06/R07
        for tid in ("sfx_ducking", "fade_in_out",
                    "aud_impact_duck", "aud_skill_duck",
                    "aud_fade_out_finale"):
            self.assertIn(
                tid, ad.PRESENTATION_EXCLUDED_TECHNIQUES)
            row = full_shot(techniques=["orbit_right", tid])
            missing = ad.missing_required_ai_fields(
                {"shots": [row]}, 1)
            self.assertTrue(any("techniques_excluded" in m
                                for m in missing), tid)

    def test_output_plan_forces_no_duck_no_fade(self):
        out = ad._merge_audio_techniques_into_output_plan(
            {"sfx_ducking": "strong", "fade_in_seconds": 1.0,
             "fade_out_seconds": 2.0, "game_volume": 1.3,
             "bgm_volume": 0.8},
            [{"techniques": ["sfx_ducking", "fade_in_out"]}])
        self.assertEqual(out["sfx_ducking"], "none")
        self.assertEqual(out["fade_in_seconds"], 0.0)
        self.assertEqual(out["fade_out_seconds"], 0.0)
        self.assertLessEqual(out["game_volume"], 1.0)

    def test_game_gain_never_positive(self):  # R08/R09
        self.assertLessEqual(
            oc._leveling_gain_db(-50.0, -20.0), 0.0)
        self.assertLessEqual(
            oc._leveling_gain_db(-50.0, -20.0,
                                 max_boost_db=3.0), 0.0)
        bal = oc._game_balance(-40.0, -20.0, 1.3, 0.55)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        cfg = oc._sanitize_cfg(
            {"fade_in_seconds": 2.0, "fade_out_seconds": 2.0,
             "game_volume": 2.0, "game_audio_kill_vol": 2.0})
        self.assertEqual(cfg["fade_in_seconds"], 0.0)
        self.assertEqual(cfg["fade_out_seconds"], 0.0)
        self.assertLessEqual(cfg["game_volume"], 1.0)
        self.assertLessEqual(cfg["game_audio_kill_vol"], 1.0)
        self.assertEqual(cfg["ai_sfx_ducking"], "none")

    def test_output_plan_not_required_duck_fade(self):
        missing = ad.missing_master_fields({
            "neg_profile": [], "total_pass_budget": 1,
            "music_interpretation": {"climax_time": 1.0,
                                     "drop_time": 1.0},
            "edit_plan": [{"shot_duration_seconds": 5.0,
                           "pre_kill_seconds": 4.0,
                           "cut_on": "beat",
                           "kill_on": "downbeat",
                           "transition_in": "cut",
                           "transition_seconds": 0.0,
                           "source": "replay"}],
            "output_plan": {"bgm_volume": 0.55,
                            "game_volume": 0.9,
                            "beat_pulse": 0.5}}, 1)
        self.assertFalse(any("sfx_ducking" in m or "fade" in m
                             for m in missing), missing)


class TestPreflightChunkSar(unittest.TestCase):
    def _shot(self):
        return {"shot_id": "shot-001", "start": 100.0,
                "end": 110.0,
                "events": [{"killer": "A", "victim": "B",
                            "time": 105.0}]}

    def test_preflight_one_side_fail(self):  # R11
        def sampler(name, s, e, side):
            if side == "victim":
                raise RuntimeError("timeout")
            return [(0.0, (0, 0, 0))] * 20
        result = traj.preflight(
            [self._shot()], sampler, progress=lambda *a: None)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["ok"], [])

    def test_preflight_insufficient_samples(self):
        result = traj.preflight(
            [self._shot()],
            lambda n, s, e, side: [(0.0, (0, 0, 0))],
            progress=lambda *a: None)
        self.assertEqual(len(result["failed"]), 2)

    def test_chunk_context_missing(self):  # R12
        self.assertTrue(s209.chunk_context_problems(
            [0, 6.5, 13.0], []))
        self.assertTrue(s209.chunk_context_problems(
            [0, 6.5, 13.0], [None, None]))

    def test_sar_mismatch(self):  # R13/R14
        good = {"width": 1920, "height": 1080,
                "pix_fmt": "yuv420p", "fps": 60.0,
                "time_base": "1/1000000", "sar": "1:1"}
        bad = dict(good, sar="800:801")
        self.assertTrue(
            s209.probe_mismatch_problems([good, bad]))
        self.assertTrue(
            s209.probe_mismatch_problems([good, None]))
        self.assertEqual(
            s209.probe_mismatch_problems([good, dict(good)]),
            [])

    def test_prompt_guard_nonconsecutive(self):  # R15
        guard = s209.PromptGuard()
        self.assertFalse(guard.check("A")[1])
        self.assertFalse(guard.check("B")[1])
        self.assertTrue(guard.check("A")[1])


class TestCameraPassAiRequired(unittest.TestCase):
    def test_pitch_ranges_identical(self):  # R05 range part
        from montage_studio import camera_solver as cs
        self.assertEqual(cs.PITCH_MIN_DEG, 25.0)
        self.assertEqual(cs.PITCH_MAX_DEG, 65.0)

    def test_ai_required_forced_in_pipeline(self):
        logs = []
        with self.assertRaises(FileNotFoundError):
            oc.one_click_pipeline(
                audio_file="/nonexistent/music.mp3",
                config={"ai_required": False},
                progress=logs.append)
        self.assertTrue(any("ai_required forced" in x
                            for x in logs), logs)
        logs2 = []
        with self.assertRaises(FileNotFoundError):
            oc.one_click_pipeline(
                audio_file="/nonexistent/music.mp3",
                config={"ai_required": False,
                        "allow_non_ai_test": True},
                progress=logs2.append)
        self.assertFalse(any("ai_required forced" in x
                             for x in logs2), logs2)

    def test_fence_stale_failure(self):
        fence = s209.GenerationFence()
        self.assertTrue(fence.record("s1", 2, True))
        self.assertFalse(fence.record("s1", 1, False))
        self.assertEqual(fence.failed_shots(), [])

    def test_cache_header(self):
        inputs = {"a": 1}
        header = {"key": s209.cache_key(inputs),
                  "inputs": inputs}
        self.assertTrue(s209.cache_header_ok(header, inputs))
        self.assertFalse(
            s209.cache_header_ok(header, {"a": 2}))


    def test_critic_no_forced_saturation(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "ai_tier": "medium",
                           "ai_saturation": 1.1}]}
        out, changed = vc.apply_critic_feedback(
            plan, {"shot-001": {"low_score": True,
                                "adjustments": []}}, {},
            lambda *a: None)
        self.assertEqual(out["shots"][0]["ai_saturation"], 1.1)
        self.assertEqual(changed, 0)

    def test_bgm_advantage_strict_and_unmeasured(self):
        for gv, bv in ((0.9, 0.55), (0.2, 1.0), (1.0, 0.2)):
            bal = oc._game_balance(-30.0, -9.0, gv, bv)
            self.assertGreaterEqual(bal["target_offset_db"],
                                    -2.0)
            self.assertLessEqual(bal["target_offset_db"], -1.5)
            self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        with self.assertRaises(ValueError):
            oc._game_balance(None, -9.0, 0.9, 0.55)

    def test_prompt_duration_matches_execution(self):
        text = (ad.JANETTO_TIER1 + ad.UNIT_SHOT_GUIDANCE)
        self.assertNotIn("中央値20", text)
        self.assertNotIn("12-30", text)
        self.assertIn("3.2-7.5", text)

    def test_cache_prompt_hash_present(self):
        self.assertTrue(ad._PROMPT_MATERIAL_HASH)
        self.assertIn("fix210", ad.DIVERSITY_SELECTION_POLICY)


if __name__ == "__main__":
    unittest.main()
