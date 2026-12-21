"""fix130 composition layer (janetto target analysis
2026-12-21): battle-unit shot grouping, occupancy target,
push-in profile, pitch coupling, dominant-colour plan,
onset-mountain sync input, lingering finale, single-
emphasis principle, critic readability axis."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import video_critic as vc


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


def _global(n=9, **kw):
    roles = (["intro"] + ["build"] * (n - 3)
             + ["climax", "outro"])[:n]
    g = {
        "mood": "cinematic", "music_start": 0.0,
        "music_duration": 5.0 * n,
        "kill_order": list(range(n)),
        "kill_order_reasons": [
            {"kill_index": i, "role": roles[i],
             "reason": f"位置{i}"} for i in range(n)],
        "music_interpretation": {"structure": "x",
                                 "climax_time": 30.0,
                                 "drop_time": 25.0,
                                 "energy_arc": "x",
                                 "reason": "x"},
        "edit_plan": [{"shot_duration_seconds": 5.0,
                       "pre_kill_seconds": 3.0,
                       "cut_on": "beat",
                       "kill_on": "downbeat",
                       "transition_in": "fade",
                       "transition_seconds": 0.1,
                       "source": "replay"}
                      for _ in range(n)],
        "output_plan": {"fade_in_seconds": 0.5,
                        "fade_out_seconds": 1.0,
                        "bgm_volume": 0.55,
                        "game_volume": 0.9,
                        "beat_pulse": 0.4,
                        "sfx_ducking": "medium",
                        "reason": "x"},
        "total_pass_budget": n + 2,
        "reason": "x",
    }
    g.update(kw)
    return g


_KILLS = [{"time": 100.0 + 60 * i, "skillshot": False,
           "multi_kill_count": 1, "killer": "A", "victim": "B"}
          for i in range(9)]
_ANALYSIS = {"duration": 120.0, "bpm": 120.0,
             "energy_curve": [0.5] * 240,
             "beats": [float(i) for i in range(120)],
             "downbeats": [float(i * 2) for i in range(60)]}


class GroupingContractTests(unittest.TestCase):
    def test_absent_groups_derive_singletons(self):
        groups, problems, derived = ad.normalize_shot_groups(
            None, 9)
        self.assertEqual(problems, [])
        self.assertTrue(derived)
        self.assertEqual(len(groups), 9)
        self.assertTrue(all(
            len(g["kill_positions"]) == 1 for g in groups))

    def test_grouped_partition_ok(self):
        groups, problems, derived = ad.normalize_shot_groups(
            [{"kill_positions": [0, 1, 2],
              "emphasis_positions": [2], "reason": "同じ戦闘"},
             {"kill_positions": [3, 4],
              "emphasis_positions": [3, 4]},
             {"kill_positions": [5, 6, 7, 8]}], 9)
        self.assertEqual(problems, [])
        self.assertFalse(derived)
        self.assertEqual([len(g["kill_positions"])
                          for g in groups], [3, 2, 4])
        # absent emphasis derives to last kill, flagged
        self.assertEqual(groups[2]["emphasis_positions"], [8])
        self.assertTrue(groups[2]["_emphasis_derived"])

    def test_broken_groups_named(self):
        _g, problems, _d = ad.normalize_shot_groups(
            [{"kill_positions": [0, 2]}], 9)
        joined = " ".join(problems)
        self.assertIn("not_consecutive", joined)
        self.assertIn("partition", joined)
        _g, problems, _d = ad.normalize_shot_groups(
            [{"kill_positions": [0, 1, 2, 3, 4],
              "emphasis_positions": [9]},
             {"kill_positions": [5, 6, 7, 8]}], 9)
        joined = " ".join(problems)
        self.assertIn("too_many_kills", joined)
        self.assertIn("emphasis_positions", joined)

    def test_missing_master_names_broken_groups_only(self):
        self.assertEqual(
            ad.missing_master_fields(_global(), 9), [])
        bad = _global(shot_groups=[{"kill_positions": [0]}])
        self.assertTrue(any(
            "shot_groups" in m
            for m in ad.missing_master_fields(bad, 9)))

    def test_cut_interval_scoring(self):
        # 9 kills grouped into 3 shots x 15s = avg 15s: clean
        g = _global(shot_groups=[
            {"kill_positions": [0, 1, 2]},
            {"kill_positions": [3, 4, 5]},
            {"kill_positions": [6, 7, 8]}])
        self.assertFalse(any(
            "cut_interval" in p
            for p in ad.composition_problems(g)))
        m = ad.composition_metrics(g)
        self.assertEqual(m["shot_count"], 3)
        self.assertEqual(m["avg_cut_interval_s"], 15.0)
        # explicit all-singleton grouping averages 5s: flagged
        g2 = _global(shot_groups=[
            {"kill_positions": [i]} for i in range(9)])
        self.assertTrue(any(
            "cut_interval_avg<10s" in p
            for p in ad.composition_problems(g2)))

    def test_validate_master_carries_composition(self):
        g = _global(
            shot_groups=[{"kill_positions": [0, 1, 2],
                          "emphasis_positions": [2]},
                         {"kill_positions": [3, 4, 5]},
                         {"kill_positions": [6, 7, 8]}],
            dominant_color_plan=[
                "teal", "teal", "gold", "violet", "violet",
                "cyan", "orange", "red", "white"],
            finale_style="lingering")
        g["shots"] = [_row() for _ in range(9)]
        plan = ad.validate_master_plan(g, _ANALYSIS, _KILLS, {})
        self.assertEqual(len(plan["shot_groups"]), 3)
        self.assertFalse(plan["shot_groups_derived"])
        self.assertEqual(plan["finale_style"], "lingering")
        self.assertEqual(
            plan["edit_plan"][1]["group_kill_positions"],
            [0, 1, 2])
        self.assertEqual(
            plan["edit_plan"][1]["dominant_color"], "teal")
        self.assertEqual(
            plan["edit_plan"][8]["finale_style"], "lingering")
        self.assertEqual(
            plan["composition_metrics"]["shot_count"], 3)


class GroupingExecutionTests(unittest.TestCase):
    def _plan(self, kill_times, groups):
        events = [{"time": t, "type": "kill",
                   "skillshot": False, "multi_kill_count": 1,
                   "killer": "A", "victim": "B"}
                  for t in kill_times]
        n = len(kill_times)
        edit = []
        for i in range(n):
            gi = next(j for j, g in enumerate(groups)
                      if i in g["kill_positions"])
            edit.append({
                "shot_duration_seconds": 5.0,
                "pre_kill_seconds": 3.0,
                "transition_seconds": 0.1,
                "shot_group_id": gi,
                "group_kill_positions":
                    groups[gi]["kill_positions"],
                "group_emphasis_positions":
                    groups[gi]["emphasis_positions"]})
        music = {"duration": 5.0 * n, "beats_in": [],
                 "downbeats_in": [], "energy_curve": [0.5] * 90}
        return oc.plan_shots(events, music, {},
                             selected_kills=list(events),
                             edit_plan=edit)

    def test_consecutive_fight_merges_to_one_shot(self):
        # kills 6s apart in one fight: 3 kills -> 1 shot 15s
        plan = self._plan(
            [100.0, 106.0, 112.0],
            [{"kill_positions": [0, 1, 2],
              "emphasis_positions": [2]}])
        shots = plan["shots"]
        self.assertEqual(len(shots), 1)
        shot = shots[0]
        self.assertEqual(shot["group_merge"], "merged")
        self.assertEqual(shot["group_kill_times"],
                         [100.0, 106.0, 112.0])
        self.assertEqual(
            shot["group_emphasis_kill_times"], [112.0])
        self.assertEqual(len(shot["events"]), 3)
        # representative (emphasis) shot_id drives direction
        self.assertEqual(shot["shot_id"], "shot-003")
        self.assertAlmostEqual(
            shot["output_end"] - shot["output_start"], 15.0)
        self.assertAlmostEqual(
            shot["end"] - shot["start"], 15.0)

    def test_infeasible_group_cutless_with_reason(self):
        # kills far apart: last kill outside allocated edit
        plan = self._plan(
            [100.0, 160.0, 220.0],
            [{"kill_positions": [0, 1, 2],
              "emphasis_positions": [2]}])
        shots = plan["shots"]
        self.assertEqual(len(shots), 3)
        for shot in shots:
            self.assertTrue(shot["group_merge"].startswith(
                "cutless:last_kill_outside"), shot)
        self.assertEqual(
            shots[1]["ai_transition_seconds"], 0.0)
        self.assertTrue(shots[1]["group_internal_boundary"])
        self.assertEqual(
            shots[2]["ai_transition_seconds"], 0.0)

    def test_merged_shot_applies_representative_row(self):
        plan = self._plan(
            [100.0, 106.0, 112.0],
            [{"kill_positions": [0, 1, 2],
              "emphasis_positions": [2]}])
        rows = [_row(camera_preset=p) for p in
                ("orbit_right", "high_crane", "push_in")]
        for i, r in enumerate(rows):
            r["shot_id"] = f"shot-{i + 1:03d}"
        master = {
            "mood": "x", "shots": rows,
            "edit_plan": [{"transition_seconds": 0.1,
                           "transition_in": "fade",
                           "source": "replay",
                           "dominant_color": "teal"}] * 3,
            "shot_groups": [{"kill_positions": [0, 1, 2],
                             "emphasis_positions": [2]}],
            "finale_style": "lingering",
            "composition_metrics": {"shot_count": 1},
        }
        ad.apply_master_shots(plan, master)
        shot = plan["shots"][0]
        self.assertEqual(shot["ai_camera_preset"], "push_in")
        self.assertEqual(shot["ai_finale_style"],
                         "lingering")
        self.assertEqual(
            plan["ai_master"]["finale_style"], "lingering")
        self.assertEqual(
            plan["ai_master"]["shot_groups"][0]
            ["kill_positions"], [0, 1, 2])

    def test_singleton_groups_unchanged(self):
        plan = self._plan(
            [100.0, 160.0],
            [{"kill_positions": [0],
              "emphasis_positions": [0]},
             {"kill_positions": [1],
              "emphasis_positions": [1]}])
        self.assertEqual(len(plan["shots"]), 2)
        self.assertNotIn("group_merge", plan["shots"][0])


class OccupancyTests(unittest.TestCase):
    def test_anchor_conversions(self):
        self.assertAlmostEqual(
            ad.occupancy_from_distance_mult(1.35), 6.0,
            places=1)
        self.assertAlmostEqual(
            ad.occupancy_from_distance_mult(0.75), 35.0,
            places=0)
        self.assertAlmostEqual(
            ad.distance_mult_from_occupancy(18.0), 0.94,
            places=2)
        self.assertAlmostEqual(
            ad.distance_mult_from_occupancy(6.0), 1.35,
            places=2)

    def test_missing_occupancy_derived_flagged(self):
        row = _row()
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertFalse(any("occupancy" in m
                             for m in missing), missing)
        self.assertTrue(row["subject_occupancy_derived"])
        self.assertAlmostEqual(
            row["subject_occupancy_target_pct"],
            ad.occupancy_from_distance_mult(1.1))

    def test_underivable_and_invalid_named(self):
        row = _row(camera_distance_mult=None)
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "subject_occupancy_target_pct" in m
            for m in missing), missing)
        row = _row(subject_occupancy_target_pct=99)
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "subject_occupancy_target_pct:99" in m
            for m in missing), missing)

    def test_explicit_occupancy_drives_distance_pitch(self):
        shot_plan = {"shots": [{"shot_id": "shot-001"}]}
        row = _row(subject_occupancy_target_pct=35,
                   camera_distance_mult=1.35,
                   camera_pitch_deg=55)
        row["shot_id"] = "shot-001"
        ad._validate_and_apply(
            shot_plan, {"mood": "x", "shots": [row]})
        shot = shot_plan["shots"][0]
        self.assertAlmostEqual(
            shot["ai_camera_distance_mult"], 0.75, places=2)
        # 35% couples to 20deg; 25-65 clamp wins + logged
        self.assertEqual(shot["ai_camera_pitch_deg"], 25.0)
        self.assertIn("ai_pitch_clamp_log", shot)
        self.assertTrue(
            shot["ai_pitch_coupled"]["clamp_applied"])


class PitchCouplingTests(unittest.TestCase):
    def test_anchors_and_clamp(self):
        self.assertAlmostEqual(
            ad.pitch_from_occupancy(6)["pitch_deg"], 55.0,
            places=1)
        self.assertAlmostEqual(
            ad.pitch_from_occupancy(18)["pitch_deg"], 30.0,
            places=1)
        hero = ad.pitch_from_occupancy(35)
        self.assertAlmostEqual(hero["raw_deg"], 20.0,
                               places=1)
        self.assertEqual(hero["pitch_deg"], 25.0)
        self.assertTrue(hero["clamp_applied"])
        self.assertFalse(
            ad.pitch_from_occupancy(10)["clamp_applied"])

    def test_pitch_mismatch_scored_only_when_explicit(self):
        cand = _row(subject_occupancy_target_pct=6,
                    camera_pitch_deg=28)
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertTrue(any(
            n.startswith("pitch_occupancy_mismatch")
            for n in info["violation_names"]), info)
        cand["subject_occupancy_derived"] = True
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertFalse(any(
            "pitch_occupancy" in n
            for n in info["violation_names"]), info)


class PushProfileTests(unittest.TestCase):
    def test_clamp_bounds(self):
        profile = ad.clamp_push_profile({
            "emphasis_primary": "push_in",
            "push_in_rate_pct_per_s": 60,
            "push_in_duration_s": 5.0,
            "push_in_curve": "accelerate",
            "pull_back_after_push": True})
        self.assertEqual(profile["push_in_rate_pct_per_s"],
                         35.0)
        self.assertEqual(profile["push_in_duration_s"], 2.5)
        self.assertEqual(
            set(profile["_clamped_fields"]),
            {"push_in_rate_pct_per_s", "push_in_duration_s"})

    def test_derived_only_for_push_primary(self):
        profile = ad.clamp_push_profile(
            {"emphasis_primary": "push_in"})
        self.assertEqual(profile["push_in_rate_pct_per_s"],
                         25.0)
        self.assertTrue(profile["pull_back_after_push"])
        profile = ad.clamp_push_profile(
            {"emphasis_primary": "blur",
             "camera_preset": "push_in"})
        self.assertEqual(profile["push_in_rate_pct_per_s"],
                         0.0)

    def test_zoom_expr_push_and_pullback(self):
        shot = {"is_finale": False, "skillshot": False,
                "ai_punch": 0.1,
                "ai_push_in_rate_pct_per_s": 30,
                "ai_push_in_duration_s": 2.0,
                "ai_push_in_curve": "accelerate",
                "ai_pull_back_after_push": True}
        expr = oc._build_zoom_expr(shot, 3.0, 5.0, 60, {})
        # amplitude capped: min(0.35, 30*2/100=0.6) = 0.35
        self.assertIn("0.3500", expr)
        self.assertIn("(1-", expr)  # pull-back decay
        shot["ai_push_in_rate_pct_per_s"] = 0
        expr0 = oc._build_zoom_expr(shot, 3.0, 5.0, 60, {})
        self.assertNotIn("0.3500", expr0)

    def test_out_of_range_scored(self):
        cand = _row(emphasis_primary="push_in",
                    push_in_rate_pct_per_s=60,
                    push_in_duration_s=1.8)
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertTrue(any(
            n.startswith("push_profile_out_of_range")
            for n in info["violation_names"]), info)


class DominantColorTests(unittest.TestCase):
    def test_plan_rules_scored(self):
        g = _global(dominant_color_plan=["cyan"] * 9)
        problems = ad.composition_problems(g)
        self.assertTrue(any("dominant_color_3inrow" in p
                            for p in problems), problems)
        self.assertTrue(any("dominant_color_unique<3" in p
                            for p in problems), problems)
        g = _global(dominant_color_plan=[
            "teal", "teal", "gold", "violet", "violet",
            "cyan", "orange", "red", "white"])
        self.assertFalse(any(
            "dominant_color" in p
            for p in ad.composition_problems(g)))

    def test_candidate_color_scoring(self):
        prev = [_row(dominant_color="cyan",
                     skillshot_color="cyan"),
                _row(dominant_color="cyan",
                     skillshot_color="cyan")]
        cand = _row(dominant_color="cyan",
                    skillshot_color="gold")
        info = ad.candidate_violation_score(
            prev, cand, total_shots=9, shot_index=2)
        names = info["violation_names"]
        self.assertIn("dominant_color_3inrow:cyan", names)
        self.assertTrue(any(
            n.startswith("dominant_color_mismatch")
            for n in names), names)

    def test_dominant_color_executes_in_wash(self):
        shot = {"ai_skillshot_emphasis": 0.8,
                "ai_skillshot_timing": "kill",
                "ai_skillshot_color": "gold",
                "ai_dominant_color": "teal",
                "ai_techniques": []}
        fx = oc._skillshot_fx(shot, 3.0, cfg={})
        self.assertEqual(fx["color"], "teal")


class OnsetSyncTests(unittest.TestCase):
    def _analysis(self):
        curve = [0.3] * 240
        # repeated rises at 20-23s = onset concentration
        for i in range(40, 48):
            curve[i] = 0.3 + 0.08 * (i - 40)
        return {"duration": 120.0, "bpm": 120.0,
                "energy_curve": curve,
                "beats": [float(i) for i in range(120)],
                "downbeats": [float(i * 2)
                              for i in range(60)]}

    def test_onset_windows_detected(self):
        windows = ad.onset_dense_windows(self._analysis())
        self.assertTrue(windows)
        self.assertTrue(any(
            w["start_s"] <= 23.0 and w["end_s"] >= 20.0
            for w in windows), windows)
        summary = ad.summarize_music_analysis(
            self._analysis())
        self.assertTrue(summary["onset_dense_windows"])

    def test_onset_times_input_and_context(self):
        analysis = dict(self._analysis())
        analysis["onset_times"] = (
            [float(i) for i in range(0, 120, 4)]
            + [20.0 + 0.25 * i for i in range(12)])
        windows = ad.onset_dense_windows(analysis)
        self.assertTrue(any(
            w["start_s"] <= 21.0 <= w["end_s"]
            for w in windows), windows)
        g = _global()
        g["music_start"] = 15.0
        ctx = ad.shot_music_context(analysis, g, 1, 9)
        self.assertIn("onset_overlap_s", ctx)
        self.assertIn("onset_dense_in_shot_s", ctx)
        prompt = ad.build_shot_prompt(
            g, _KILLS, 1, [], analysis=analysis)
        self.assertIn("onset_overlap_s=", prompt)
        gprompt = ad.build_global_prompt(
            analysis, _KILLS, {})
        self.assertIn("onset集中区間", gprompt)
        self.assertIn("shot_groups", gprompt)


class FinaleStyleTests(unittest.TestCase):
    def test_styles_and_derived(self):
        style, derived, problems = ad.normalize_finale_style(
            "lingering")
        self.assertEqual((style, derived, problems),
                         ("lingering", False, []))
        style, derived, _p = ad.normalize_finale_style(None)
        self.assertEqual((style, derived), ("climax", True))
        _s, _d, problems = ad.normalize_finale_style("boom")
        self.assertEqual(problems, ["finale_style:boom"])
        bad = _global(finale_style="boom")
        self.assertTrue(any(
            "finale_style" in m
            for m in ad.missing_master_fields(bad, 9)))

    def test_finale_style_in_prompts(self):
        gprompt = ad.build_global_prompt(
            _ANALYSIS, _KILLS, {})
        self.assertIn(
            "climax|lingering|hero_hold|pull_back_fade",
            gprompt)


class EmphasisSingleTests(unittest.TestCase):
    def test_stacking_scored_not_hard(self):
        cand = _row(emphasis_primary="push_in",
                    shake=1.4, shake_intensity="strong",
                    motion_blur="strong",
                    bloom_opacity=0.22,
                    flash_brightness=0.2)
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertTrue(any(
            n.startswith("emphasis_stacking")
            for n in info["violation_names"]), info)
        hint = ad.diversity_correction_hint(
            [], cand, info, 8, 0)
        self.assertIn("強調単一原則", hint)
        # gate does not hard-stop a stacking row
        missing = ad.missing_required_ai_fields(
            {"shots": [dict(cand)]}, 1)
        self.assertFalse(any("emphasis" in m
                             for m in missing), missing)

    def test_ordinary_row_not_stacking(self):
        cand = _row(emphasis_primary="blur")
        info = ad.candidate_violation_score(
            [], cand, total_shots=8, shot_index=0)
        self.assertFalse(any(
            "emphasis_stacking" in n
            for n in info["violation_names"]), info)

    def test_invalid_primary_named_and_derived(self):
        row = _row(emphasis_primary="everything")
        missing = ad.missing_required_ai_fields(
            {"shots": [row]}, 1)
        self.assertTrue(any(
            "emphasis_primary:everything" in m
            for m in missing), missing)
        row = _row()
        ad.missing_required_ai_fields({"shots": [row]}, 1)
        self.assertIn(row["emphasis_primary"],
                      ad.VALID_EMPHASIS_PRIMARY)
        self.assertTrue(row["emphasis_primary_derived"])


class CriticReadabilityTests(unittest.TestCase):
    def test_old_response_compat(self):
        norm = vc._normalise_evaluation({
            "vividness": 4, "color_harmony": 4,
            "motion_energy": 4, "adjustments": [],
            "reason": "x"})
        self.assertIsNone(norm["readability"])
        self.assertFalse(norm["readability_low"])
        self.assertEqual(norm["score_average"], 4.0)
        self.assertFalse(norm["low_score"])

    def test_readability_axis(self):
        norm = vc._normalise_evaluation({
            "vividness": 5, "color_harmony": 5,
            "motion_energy": 5, "readability": 1,
            "adjustments": [], "reason": "読めない"})
        self.assertEqual(norm["readability"], 1)
        self.assertTrue(norm["readability_low"])
        # vividness average unchanged by the new axis
        self.assertEqual(norm["score_average"], 5.0)
        self.assertFalse(norm["low_score"])

    def test_low_readability_no_vividness_boost(self):
        shot = {"shot_id": "shot-001", "ai_tier": "hot",
                "ai_bloom_opacity": 0.1,
                "ai_saturation": 1.0, "ai_contrast": 1.0,
                "ai_shake": 0.5, "ai_punch": 0.1}
        ev = {"vividness": 5, "color_harmony": 5,
              "motion_energy": 5, "readability": 1,
              "adjustments": ["boost_bloom"],
              "reason": "読めない"}
        plan, changed = vc.apply_critic_feedback(
            {"shots": [shot]}, {"shot-001": ev}, {},
            progress=lambda *a: None)
        self.assertEqual(changed, 0)
        self.assertEqual(ev["decision"], "readability_low")
        self.assertEqual(
            plan["shots"][0]["ai_bloom_opacity"], 0.1)

    def test_low_readability_triggers_reselect(self):
        shot = {"shot_id": "shot-001", "ai_tier": "hot",
                "ai_techniques": ["fx_radial_blur"]}
        ev = {"vividness": 5, "color_harmony": 5,
              "motion_energy": 5, "readability": 2,
              "adjustments": [], "reason": "ぼけすぎ"}
        with mock.patch.object(
                vc, "reselect_shot_techniques",
                return_value={"succeeded": True,
                              "added": [], "removed": []}
                ) as reselect:
            _plan, diag = vc.apply_critic_reselect(
                {"shots": [shot]}, {"shot-001": ev}, {},
                progress=lambda *a: None)
        self.assertEqual(diag["reselect_attempted"], 1)
        reselect.assert_called_once()


class PromptCompositionTests(unittest.TestCase):
    def test_shot_prompt_carries_composition(self):
        g = _global(
            shot_groups=[{"kill_positions": [0, 1, 2],
                          "emphasis_positions": [2]}]
            + [{"kill_positions": [i]}
               for i in range(3, 9)],
            dominant_color_plan=[
                "teal", "teal", "gold", "violet", "violet",
                "cyan", "orange", "red", "white"],
            finale_style="lingering")
        _i, edit, _o = ad.validate_edit_output_plan(
            g, 9, 120.0)
        g["edit_plan"] = edit
        prompt = ad.build_shot_prompt(
            g, _KILLS, 2, [], analysis=_ANALYSIS)
        for token in ("subject_occupancy_target_pct",
                      "emphasis_primary", "dominant_color",
                      "push_in_rate_pct_per_s",
                      "pull_back_after_push",
                      "shot_group=[0, 1, 2]",
                      "dominant_color=gold",
                      "finale_style=lingering",
                      "onset_overlap_s="):
            self.assertIn(token, prompt)


if __name__ == "__main__":
    unittest.main()
