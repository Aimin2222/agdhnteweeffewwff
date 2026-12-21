"""fix130 director: effective kill effects, catalog audit,
selection contract, usage table, novelty, kill camera."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad


def _row(**kw):
    row = {
        "tier": "medium", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 1.1,
        "camera_yaw_offset_deg": 0, "camera_pitch_deg": 42,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.6, "victim": 0.4},
        "target_focus_fallback": ["killer_only", "victim_only"],
        "punch_strength": 0.1, "transition_in": "fade",
        "speed_ramp_fast": 1.07, "speed_ramp_slow": 0.7,
        "skillshot_color": "gold", "skillshot_timing": "kill",
        "skillshot_emphasis": 0.6, "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16, "shake": 0.5,
        "shake_intensity": "medium",
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "zoom_punch", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "mid", "pitch_band": "mid",
        "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_radial_blur"],
        "camera_kill_moment": {
            "primary_technique": "cam_push_in_fast",
            "secondary_technique": None,
            "intensity": "medium", "timing": "at"},
        "reason": "test",
    }
    row.update(kw)
    return row


def _global(n=8):
    return {
        "mood": "x", "music_start": 0.0,
        "music_duration": 5.0 * n, "kill_order": list(range(n)),
        "edit_plan": [{"shot_duration_seconds": 5.0,
                       "pre_kill_seconds": 3.0,
                       "transition_in": "fade",
                       "transition_seconds": 0.1,
                       "source": "replay"} for _ in range(n)],
        "music_interpretation": {"climax_time": 30.0,
                                 "drop_time": 25.0},
    }


_KILLS = [{"time": 100.0 + 60 * i, "skillshot": False,
           "multi_kill_count": 1, "killer": "A", "victim": "B"}
          for i in range(8)]
_ANALYSIS = {"duration": 120.0, "bpm": 120.0,
             "energy_curve": [0.5] * 240,
             "downbeats": [float(i * 2) for i in range(60)]}


class EffectiveKillEffectsTests(unittest.TestCase):
    def test_mapped_in_order_max2(self):
        self.assertEqual(
            ad.effective_kill_effects(
                ["cam_orbit_sweep", "fx_radial_blur",
                 "fx_edge_pop"], "zoom_punch"),
            ["radial_blur", "edge_pop"])
        self.assertEqual(
            ad.effective_kill_effects(
                ["fx_edge_pop", "fx_radial_blur",
                 "fx_light_streak"], "zoom_punch"),
            ["edge_pop", "radial_blur"])

    def test_none_mapped_falls_back_to_declared(self):
        self.assertEqual(
            ad.effective_kill_effects(
                ["push_in_cam", "col_noir"], "zoom_punch"),
            ["zoom_punch"])
        self.assertEqual(
            ad.effective_kill_effects(["push_in_cam"], None),
            [])

    def test_scoring_uses_effective_not_declared(self):
        # montage_26 shape: declared varies, effective repeats
        prev = [_row(kill_effect=e) for e in
                ("zoom_punch", "flash")]
        cand = _row(kill_effect="bloom_burst")
        info = ad.candidate_violation_score(
            prev, cand, total_shots=8, shot_index=2)
        self.assertIn("kill_effect_3inrow:radial_blur",
                      info["violation_names"])
        self.assertEqual(info["declared_kill_effect"],
                         "bloom_burst")
        self.assertEqual(info["effective_kill_effects"],
                         ["radial_blur"])

    def test_metrics_declared_vs_effective(self):
        rows = [_row(kill_effect="zoom_punch")
                for _ in range(3)]
        m = ad.diversity_metrics(rows)
        self.assertEqual(m["declared_kill_effects"],
                         ["zoom_punch"] * 3)
        self.assertEqual(m["effective_kill_effects"],
                         [["radial_blur"]] * 3)
        self.assertEqual(m["kill_effect_unique"], 1)
        self.assertEqual(m["effective_kill_effect_unique"], 1)


class SelectionContractTests(unittest.TestCase):
    def test_cap6_ok_7_named(self):
        six = ["push_in_cam", "fx_radial_blur", "col_noir",
               "tr_dissolve", "aud_impact_duck",
               "fx_speed_lines"]
        missing = ad.missing_required_ai_fields(
            {"shots": [_row(techniques=six)]}, 1)
        self.assertFalse(any("techniques" in m
                             for m in missing), missing)
        seven = six + ["fx_skill_aura"]
        missing = ad.missing_required_ai_fields(
            {"shots": [_row(techniques=seven)]}, 1)
        self.assertTrue(any("techniques_too_many:7>6" in m
                            for m in missing), missing)

    def test_unknown_named_not_dropped(self):
        row = _row(techniques=["push_in_cam", "fx_nope_id"])
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "techniques_unknown:fx_nope_id" in m
            for m in missing), missing)
        self.assertIn("fx_nope_id", row["techniques"])

    def test_conflict_named(self):
        row = _row(techniques=["fx_monochrome_flash",
                               "fx_skill_color_wash"])
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "technique_conflict:fx_monochrome_flash+"
            "fx_skill_color_wash" in m for m in missing),
            missing)
        row2 = _row(techniques=["fx_color_invert", "flash"])
        missing2 = ad.missing_required_ai_fields(
            {"shots": [row2]}, 1)
        self.assertTrue(any("fx_color_invert+flash" in m
                            for m in missing2), missing2)

    def test_kill_effect_mapped_over2_named(self):
        row = _row(techniques=["fx_radial_blur", "fx_edge_pop",
                               "fx_light_streak"])
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "kill_effect_techniques_too_many" in m
            for m in missing), missing)

    def test_shake_intensity_validation(self):
        missing = ad.missing_required_ai_fields(
            {"shots": [_row(shake_intensity="huge")]}, 1)
        self.assertIn("shot-001:shake_intensity", missing)
        row = _row()
        del row["shake_intensity"]
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertNotIn("shot-001:shake_intensity", missing)


class CatalogTests(unittest.TestCase):
    def test_descriptions_and_execution_cover_all(self):
        for tid in ad.VALID_TECHNIQUES:
            self.assertIn(tid, ad.TECHNIQUE_DESCRIPTIONS)
            self.assertTrue(ad.TECHNIQUE_DESCRIPTIONS[tid])
            self.assertIn(tid, ad.TECHNIQUE_EXECUTION)
            self.assertIn(tid, ad.TECHNIQUE_CATALOG_COMPACT)

    def test_removed_ids_absent(self):
        for tid in ("keyframe_camera", "cam_focus_pull",
                    "cam_focus_push"):
            self.assertNotIn(tid, ad.VALID_TECHNIQUES)
            self.assertIn(tid, ad.REMOVED_TECHNIQUES)

    def test_shake_and_new_fx_present(self):
        for tid in ad.SHAKE_TECHNIQUES + (
                "fx_rgb_split", "fx_anamorphic_streak",
                "fx_halation", "col_duotone", "col_split_tone",
                "fx_zoom_blur_center", "fx_silhouette_glow",
                "fx_afterimage", "fx_shockwave",
                "fx_particle_burst"):
            self.assertIn(tid, ad.VALID_TECHNIQUES)

    def test_radial_blur_real_params(self):
        desc = ad.TECHNIQUE_DESCRIPTIONS["fx_radial_blur"]
        for token in ("中心保護", "sigma2.0", "±0.15s",
                      "最大2"):
            self.assertIn(token, desc)


class PromptTests(unittest.TestCase):
    def test_usage_table_top_attempt0(self):
        prev = [_row(techniques=["cam_orbit_sweep",
                                 "col_teal_orange"])
                for _ in range(3)]
        prompt = ad.build_shot_prompt(
            _global(), _KILLS, 3, prev, analysis=_ANALYSIS)
        self.assertTrue(prompt.startswith("# 使用回数表"))
        self.assertIn("cam_orbit_sweepx3", prompt)
        self.assertIn("3回以上で使用禁止: cam_orbit_sweep",
                      prompt)
        self.assertIn("未使用優先id", prompt)
        self.assertIn("fx_mosaic_character", prompt)

    def test_no_anchor_example(self):
        prompt = ad.build_shot_prompt(
            _global(), _KILLS, 0, [], analysis=_ANALYSIS)
        for line in prompt.splitlines():
            if '"techniques":' in line:
                self.assertNotIn("cam_orbit_sweep", line)
                self.assertNotIn("fx_edge_pop", line)
                self.assertNotIn("col_teal_orange", line)

    def test_unused_first_ordering(self):
        prev = [_row(techniques=["orbit", "push_in_cam"])]
        catalog = ad._compact_technique_catalog(prev)
        camera_line = [l for l in catalog.splitlines()
                       if l.startswith("[camera]")][0]
        self.assertLess(camera_line.index("cam_hold_still"),
                        camera_line.index("orbit("))
        self.assertLess(camera_line.index("pull_back_cam"),
                        camera_line.index("push_in_cam"))

    def test_scene_candidates_fix127_and_skill_allowed(self):
        prompt = ad.build_shot_prompt(
            _global(), _KILLS, 0, [], analysis=_ANALYSIS)
        for token in ("fx_skill_aura", "fx_speed_lines",
                      "fx_mosaic_character", "skillshot=0でも",
                      "cam_hold_still", "何もしないも正当",
                      "camera_kill_moment"):
            self.assertIn(token, prompt)


class NoveltyTests(unittest.TestCase):
    def test_novelty_bonus_negative_score_zero_raw(self):
        cand = _row(techniques=["fx_mosaic_character",
                                "fx_skill_aura"])
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        # 2 unused systems (-8) + 2 unused ids (-4); score
        # keeps its old meaning (violation only, 0 = clean)
        # and the bonus lives in ranking_score.
        self.assertEqual(info["novelty_bonus"], -12)
        self.assertEqual(info["raw_count"], 0)
        self.assertEqual(info["score"], 0)
        self.assertEqual(info["violation_score"], 0)
        self.assertEqual(info["ranking_score"], -12)

    def test_zero_violation_beats_novel_violating(self):
        records = [
            {"attempt": 0, "score": 10, "violation_score": 10,
             "ranking_score": -20, "novelty_bonus": -30,
             "raw_count": 1},
            {"attempt": 1, "score": 0, "violation_score": 0,
             "ranking_score": -2, "novelty_bonus": -2,
             "raw_count": 0},
        ]
        self.assertEqual(
            ad.choose_best_candidate(records)["attempt"], 1)

    def test_novelty_decides_equal_violations(self):
        records = [
            {"attempt": 0, "score": 5, "violation_score": 5,
             "ranking_score": 5, "novelty_bonus": 0,
             "raw_count": 1},
            {"attempt": 1, "score": 5, "violation_score": 5,
             "ranking_score": -7, "novelty_bonus": -12,
             "raw_count": 1},
        ]
        self.assertEqual(
            ad.choose_best_candidate(records)["attempt"], 1)


class KillCameraTests(unittest.TestCase):
    def test_18_plus_shake5(self):
        self.assertEqual(len(ad.KILL_CAMERA_TECHNIQUES_18), 18)
        self.assertEqual(len(ad.KILL_CAMERA_TECHNIQUES), 23)
        self.assertIn("cam_tilt_down",
                      ad.KILL_CAMERA_TECHNIQUES_18)
        for tid in ad.KILL_CAMERA_TECHNIQUES:
            self.assertIn(tid, ad.VALID_TECHNIQUES)
            self.assertIn(tid, ad.TECHNIQUE_DESCRIPTIONS)

    def test_camera_kill_moment_required_named(self):
        row = _row(techniques=["col_noir"], camera_preset="none")
        del row["camera_kill_moment"]
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertIn("shot-001:camera_kill_moment", missing)

    def test_camera_kill_moment_invalid_named(self):
        row = _row(camera_kill_moment={
            "primary_technique": "cam_nope",
            "secondary_technique": "also_nope",
            "intensity": "huge", "timing": "whenever"})
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        for field in ("primary_technique",
                      "secondary_technique", "intensity",
                      "timing"):
            self.assertIn(
                f"shot-001:camera_kill_moment.{field}", missing)

    def test_old_plan_derives_from_named_technique(self):
        row = _row(techniques=["cam_hold_still", "col_noir"])
        del row["camera_kill_moment"]
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertNotIn("shot-001:camera_kill_moment",
                         missing)
        self.assertTrue(
            row["camera_kill_moment"]["_derived"])
        self.assertEqual(
            row["camera_kill_moment"]["primary_technique"],
            "cam_hold_still")

    def test_old_cache_preset_derivation_only_when_allowed(self):
        # fix130 compat: derivation from the AI's own chosen
        # camera_preset is always allowed (_derived logged);
        # with no preset/technique named it stays missing
        # (test_camera_kill_moment_required_named).
        row = _row(techniques=["col_noir"])
        del row["camera_kill_moment"]
        cached = dict(row)
        missing = ad.missing_required_ai_fields(
            {"shots": [cached]}, 1,
            allow_derived_camera_kill_moment=True)
        self.assertNotIn("shot-001:camera_kill_moment",
                         missing)
        self.assertEqual(
            cached["camera_kill_moment"]["primary_technique"],
            "cam_push_in_slow")
        self.assertTrue(cached["camera_kill_moment"]["_derived"])

    def test_hold_ratio_and_unique_metrics(self):
        rows = []
        primaries = ["cam_hold_still"] * 3 + [
            "cam_push_in_fast", "cam_orbit_reverse",
            "shake_sway"]
        for primary in primaries:
            rows.append(_row(camera_kill_moment={
                "primary_technique": primary,
                "secondary_technique": None,
                "intensity": "medium", "timing": "at"}))
        m = ad.diversity_metrics(rows)
        self.assertEqual(m["unique_camera_techniques"], 4)
        self.assertEqual(m["camera_hold_ratio"], 0.5)
        self.assertEqual(m["camera_consecutive_max"], 3)
        problems = ad.system_diversity_problems(rows)
        self.assertTrue(any("camera_hold_ratio>0.4" in p
                            for p in problems), problems)
        self.assertTrue(any("camera_consecutive_max>2" in p
                            for p in problems), problems)

    def test_hold_not_penalised_below_ratio(self):
        cand = _row(camera_kill_moment={
            "primary_technique": "cam_hold_still",
            "secondary_technique": None,
            "intensity": "weak", "timing": "at"})
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertFalse(any("hold" in n for n in
                             info["violation_names"]), info)

    def test_camera_gate_skips_plan_without_ckm_data(self):
        rows = [_row(techniques=["push_in_cam",
                                 "fx_lens_barrel"])
                for _ in range(8)]
        for r in rows:
            del r["camera_kill_moment"]
        problems = ad.system_diversity_problems(rows)
        self.assertFalse(any(
            "unique_camera_techniques" in p
            or "camera_hold_ratio" in p
            or "camera_consecutive" in p
            for p in problems), problems)
        # derived-only data does not score per-shot either
        prev = []
        for r in rows[:7]:
            r["camera_kill_moment"] = {
                "primary_technique": "cam_orbit_accel",
                "secondary_technique": None,
                "intensity": "medium", "timing": "at",
                "_derived": True}
            prev.append(r)
        cand = dict(rows[7])
        cand["camera_kill_moment"] = dict(
            prev[0]["camera_kill_moment"])
        info = ad.candidate_violation_score(
            prev, cand, total_shots=8, shot_index=7)
        self.assertFalse(any(
            "kill_camera" in n or "camera_" in n
            for n in info["violation_names"]), info)

    def test_declared_light_ratio_named_beside_effective(self):
        rows = [_row(techniques=["push_in_cam",
                                 "fx_lens_barrel"],
                     kill_effect="flash")
                for _ in range(6)]
        m = ad.diversity_metrics(rows)
        self.assertEqual(m["effective_light_ratio"], 0.0)
        self.assertEqual(m["declared_light_ratio"], 1.0)
        problems = ad.system_diversity_problems(rows)
        self.assertTrue(any(
            "light_ratio>0.5" in p and "declared=1.00" in p
            for p in problems), problems)


class FieldMappingTests(unittest.TestCase):
    def test_label_ids_execute_via_fields(self):
        shot = {"shot_id": "shot-001", "speed_ramp": {
            "segments": [{"start": 0, "end": 2, "speed": 1.0},
                         {"start": 2, "end": 4, "speed": 0.8}]},
            "pre_kill_seconds": 2.0}
        plan = {"shots": [shot]}
        row = _row(techniques=["cam_orbit_sweep", "tr_radial",
                               "lut_sun", "spd_slow_kill",
                               "aud_impact_duck",
                               "saturation_boost"])
        row["shot_id"] = "shot-001"
        ad._validate_and_apply(plan, {"shots": [row]})
        self.assertEqual(shot["ai_viewpoint_sequence"],
                         ["orbit_left", "orbit_right"])
        self.assertEqual(shot["ai_transition"], "radial")
        self.assertEqual(shot["ai_lut"], "sun")
        self.assertLessEqual(
            shot["speed_ramp"]["segments"][1]["speed"], 0.60)
        self.assertGreaterEqual(shot["ai_saturation"], 1.20)
        self.assertEqual(
            plan["ai_output_plan"]["sfx_ducking"], "strong")
        self.assertEqual(shot["ai_declared_kill_effect"],
                         "zoom_punch")
        self.assertEqual(shot["ai_effective_kill_effects"],
                         ["zoom_punch"])
        self.assertEqual(
            shot["ai_camera_kill_moment"]["primary_technique"],
            "cam_push_in_fast")


if __name__ == "__main__":
    unittest.main()
