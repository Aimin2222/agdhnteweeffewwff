"""fix131: neg_* negative techniques, Tier1/2 prompts,
janetto technique-book ids, metrics."""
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
        "contrast": 1.08, "bloom_opacity": 0.16, "shake": 0.0,
        "shake_intensity": "medium",
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "none", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "mid", "pitch_band": "mid",
        "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["wide_establish", "col_cool_blue"],
        "camera_kill_moment": {
            "primary_technique": "cam_hold_still",
            "secondary_technique": None,
            "intensity": "weak", "timing": "at"},
        "subject_occupancy_target_pct": 10,
        "emphasis_primary": "none",
        "dominant_color": "gold",
        "reason": "test",
    }
    row.update(kw)
    return row


class NegCatalogTest(unittest.TestCase):
    def test_eight_neg_ids_with_descriptions(self):
        self.assertEqual(len(ad.NEG_TECHNIQUES), 8)
        for t in ad.NEG_TECHNIQUES:
            self.assertIn(t, ad.NEG_DESCRIPTIONS)
            # neg ids are NOT techniques (separate quota)
            self.assertNotIn(t, ad.VALID_TECHNIQUES)

    def test_catalog_164_all_executable(self):
        self.assertEqual(len(ad.VALID_TECHNIQUES), 164)
        for t in ad.VALID_TECHNIQUES:
            self.assertIn(t, ad.TECHNIQUE_DESCRIPTIONS)
            self.assertIn(t, ad.TECHNIQUE_SYSTEMS)
            self.assertIn(t, ad.TECHNIQUE_EXECUTION)

    def test_new_ids_present(self):
        self.assertIn("cam_decisive_hold", ad.VALID_TECHNIQUES)
        self.assertIn("col_low_saturation_aftermath",
                      ad.VALID_TECHNIQUES)
        # guideline/alternative ids are not added
        self.assertNotIn("fx_white_sky_backdrop",
                         ad.VALID_TECHNIQUES)
        self.assertNotIn("fx_skill_vfx_only",
                         ad.VALID_TECHNIQUES)

    def test_numeric_updates_in_descriptions(self):
        self.assertIn("+20-35%/s",
                      ad.TECHNIQUE_DESCRIPTIONS[
                          "cam_push_in_slow"])
        self.assertIn("5-12%",
                      ad.TECHNIQUE_DESCRIPTIONS[
                          "wide_establish"])
        self.assertIn("20-30",
                      ad.TECHNIQUE_DESCRIPTIONS["low_hero"])
        self.assertIn("13-40",
                      ad.TECHNIQUE_DESCRIPTIONS["tr_cut"])


class NegGateTest(unittest.TestCase):
    def test_no_shake_blocks_ids_ckm_and_numeric(self):
        row = _row(techniques=["shake_sway", "col_cool_blue"],
                   shake=0.5)
        probs = ad.neg_conflicts(row, ["neg_no_shake"])
        self.assertIn("neg_conflict:neg_no_shake+shake_sway",
                      probs)
        self.assertIn("neg_conflict:neg_no_shake+shake", probs)
        row = _row(camera_kill_moment={
            "primary_technique": "shake_sway",
            "secondary_technique": None,
            "intensity": "weak", "timing": "at"})
        self.assertTrue(ad.neg_conflicts(
            row, ["neg_no_shake"]))

    def test_no_flash_blocks_real_ids_and_kill_effect(self):
        row = _row(techniques=["flash", "col_cool_blue"],
                   kill_effect="bloom_burst")
        probs = ad.neg_conflicts(row, ["neg_no_flash"])
        self.assertIn("neg_conflict:neg_no_flash+flash", probs)
        self.assertTrue(any("kill_effect:bloom_burst" in p
                            for p in probs))

    def test_no_extra_fx_allows_skill_glow_only(self):
        ok = _row(techniques=["skill_glow", "wide_establish"])
        self.assertEqual(ad.neg_conflicts(
            ok, ["neg_no_extra_fx"]), [])
        bad = _row(techniques=["fx_skill_aura",
                               "wide_establish"])
        self.assertTrue(ad.neg_conflicts(
            bad, ["neg_no_extra_fx"]))

    def test_no_fullscreen_blur_allows_peripheral(self):
        ok = _row(techniques=["fx_radial_blur",
                              "fx_depth_blur"],
                  kill_effect="radial_blur")
        self.assertEqual(ad.neg_conflicts(
            ok, ["neg_no_fullscreen_blur"]), [])
        bad = _row(techniques=["fx_soft_focus",
                               "wide_establish"])
        self.assertTrue(ad.neg_conflicts(
            bad, ["neg_no_fullscreen_blur"]))

    def test_no_xfade_blocks_tr_except_cut(self):
        bad = _row(techniques=["tr_dissolve", "wide_establish"])
        self.assertTrue(ad.neg_conflicts(
            bad, ["neg_no_xfade"]))
        ok = _row(techniques=["tr_cut", "wide_establish"])
        self.assertEqual(ad.neg_conflicts(
            ok, ["neg_no_xfade"]), [])

    def test_no_repush_allows_pre_kill_push(self):
        ok = _row(camera_kill_moment={
            "primary_technique": "cam_push_in_slow",
            "secondary_technique": None,
            "intensity": "medium", "timing": "before"})
        self.assertEqual(ad.neg_conflicts(
            ok, ["neg_no_repush"]), [])
        bad = _row(techniques=["cam_push_in_after_kill",
                               "wide_establish"])
        self.assertTrue(ad.neg_conflicts(
            bad, ["neg_no_repush"]))

    def test_no_kill_text(self):
        row = _row(ai_text="KILL")
        self.assertTrue(ad.neg_conflicts(
            row, ["neg_no_kill_text"]))
        self.assertEqual(ad.neg_conflicts(
            _row(), ["neg_no_kill_text"]), [])

    def test_shot_neg_union_with_profile(self):
        row = _row(neg=["neg_no_flash"],
                   techniques=["bloom", "wide_establish"])
        probs = ad.missing_required_ai_fields(
            {"shots": [row]}, 1, neg_profile=[])
        self.assertTrue(any("neg_conflict:neg_no_flash" in p
                            for p in probs))

    def test_shot_neg_cap_and_unknown_named(self):
        row = _row(neg=list(ad.NEG_TECHNIQUES[:5]))
        probs = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any("neg_too_many" in p for p in probs))
        row = _row(neg=["neg_bogus"])
        probs = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any("neg_unknown" in p for p in probs))

    def test_neg_not_in_techniques_cap(self):
        # 6 techniques + 4 neg is legal (separate quota)
        row = _row(
            techniques=["wide_establish", "col_cool_blue",
                        "cam_hold_still", "tr_cut",
                        "aud_beat_pulse", "spd_ramp_down"],
            neg=["neg_no_shake", "neg_no_flash",
                 "neg_no_kill_text", "neg_no_xfade"])
        probs = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertFalse(any("techniques_too_many" in p
                             or "neg_" in p for p in probs),
                         probs)


class NegGlobalTest(unittest.TestCase):
    def test_profile_required_empty_allowed(self):
        self.assertEqual(ad.neg_global_problems(
            {"edit_plan": []}), ["neg_profile"])
        self.assertEqual(ad.neg_global_problems(
            {"neg_profile": [], "edit_plan": []}), [])

    def test_profile_cap_and_unknown(self):
        probs = ad.neg_global_problems({
            "neg_profile": list(ad.NEG_TECHNIQUES) + ["x"],
            "edit_plan": []})
        self.assertTrue(any("neg_profile_unknown" in p
                            for p in probs))

    def test_no_xfade_transition_seconds(self):
        probs = ad.neg_global_problems({
            "neg_profile": ["neg_no_xfade"],
            "edit_plan": [{"transition_seconds": 0.15}]})
        self.assertTrue(any("neg_no_xfade" in p for p in probs))
        self.assertEqual(ad.neg_global_problems({
            "neg_profile": ["neg_no_xfade"],
            "edit_plan": [{"transition_seconds": 0.0}]}), [])

    def test_no_rapid_cut_group_duration(self):
        base = {"neg_profile": ["neg_no_rapid_cut"],
                "edit_plan": [
                    {"shot_duration_seconds": 4.5},
                    {"shot_duration_seconds": 4.5}]}
        grouped = dict(base, shot_groups=[
            {"kill_positions": [0, 1]}])
        self.assertEqual(ad.neg_global_problems(grouped), [])
        single = dict(base, shot_groups=[
            {"kill_positions": [0]}, {"kill_positions": [1]}])
        self.assertTrue(ad.neg_global_problems(single))


class NegPromptTest(unittest.TestCase):
    def test_global_prompt_tier1_and_profile(self):
        p = ad.build_global_prompt(
            {"duration": 60, "bpm": 120}, [{"time": 1}], {})
        self.assertIn("janetto型モンタージュの原則", p)
        self.assertIn("neg_profile", p)
        for t in ad.NEG_TECHNIQUES:
            self.assertIn(t, p)

    def test_shot_prompt_tier1_tier2_fewshot(self):
        gp = {"kill_order": [0],
              "edit_plan": [{"shot_duration_seconds": 5,
                             "pre_kill_seconds": 3}],
              "neg_profile": ["neg_no_shake"]}
        p = ad.build_shot_prompt(gp, [{"time": 1}], 0, [],
                                 analysis={"duration": 60})
        self.assertIn("janetto型モンタージュの原則", p)
        self.assertIn("Tier2", p)
        self.assertIn("選択例", p)
        self.assertIn('"neg":', p)
        for t in ad.NEG_TECHNIQUES:
            self.assertIn(t, p)
        # Tier1 at the head
        self.assertLess(p.index("janetto型"),
                        p.index("使用回数表"))


class NegMetricsTest(unittest.TestCase):
    def test_metrics_keys_and_rates(self):
        m = ad.neg_metrics({
            "neg_profile": ["neg_no_shake"],
            "shots": [_row(neg=["neg_no_flash"]),
                      _row(techniques=["fx_skill_aura",
                                       "wide_establish"],
                           ai_text="KILL")],
            "edit_plan": [
                {"shot_duration_seconds": 9,
                 "transition_seconds": 0.0},
                {"shot_duration_seconds": 9,
                 "transition_seconds": 0.15}],
            "shot_groups": [{"kill_positions": [0]},
                            {"kill_positions": [1]}]})
        self.assertTrue(m["plan_neg_profile_declared"])
        self.assertEqual(m["neg_declaration_rate"], 1.0)
        self.assertEqual(m["neg_no_shake_rate"], 1.0)
        self.assertEqual(m["cut_cadence_avg_s"], 9.0)
        self.assertEqual(m["cut_cadence_min_s"], 9.0)
        self.assertEqual(m["kill_moment_extra_fx_rate"], 0.5)
        self.assertEqual(m["kill_text_present_rate"], 0.5)
        self.assertEqual(m["xfade_usage_rate"], 0.5)
        self.assertEqual(m["fullscreen_blur_rate"], 0.0)

    def test_cache_policy_bumped(self):
        self.assertEqual(ad.DIVERSITY_SELECTION_POLICY,
                         "fix131-neg-profile-v1")


class NewIdExecutionTest(unittest.TestCase):
    def test_decisive_hold_field_effects(self):
        shot = {"ai_shake": 0.8, "ai_punch": 0.2}
        applied = ad._apply_technique_field_effects(
            shot, ["cam_decisive_hold"])
        self.assertEqual(shot["ai_shake"], 0.0)
        self.assertEqual(shot["ai_decisive_hold_seconds"], 1.0)
        self.assertIn("ai_decisive_hold_seconds", applied)

    def test_low_saturation_render_filter(self):
        from montage_studio import one_click as oc
        shot = {"shot_id": "shot-001",
                "ai_techniques": [
                    "col_low_saturation_aftermath"]}
        filters = oc._technique_extra_filters(shot, 2.0)
        self.assertTrue(any("hue=s=0.60" in f
                            for f in filters), filters)


if __name__ == "__main__":
    unittest.main()
