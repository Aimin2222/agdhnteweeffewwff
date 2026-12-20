"""fix128 Workstream A: completion-first best-of-N diversity.

Bug being fixed: per-shot diversity/energy was checked only on
attempt 0, so a correction answer was accepted unchecked and
the assembled plan was WARN-only (montage_17: cam_orbit_sweep
13/13).  Now every required-field-valid AI candidate inside
the existing range(3) budget is scored with transparent
weights, zero violations accept immediately, otherwise the
least-violating AI candidate is kept.  The program never
invents/swaps a field or technique id.
"""
import copy
import sys
import unittest
from pathlib import Path
from unittest import mock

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
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "edge_pop", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "mid", "pitch_band": "mid",
        "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_lens_barrel"],
        "reason": "test",
    }
    row.update(kw)
    return row


_TECH_PAIRS = [
    ["push_in_cam", "fx_lens_barrel"],
    ["spd_slow_kill", "col_teal_orange"],
    ["fx_glow_soft", "fx_edge_pop"],
    ["tr_dissolve", "aud_impact_duck"],
]
_EFFECTS = ["lens_barrel", "edge_pop", "afterimage",
            "monochrome_flash", "radial_blur"]
_COLORS = ["gold", "cyan", "red", "violet", "orange"]
_PRESETS = ["orbit_right", "push_in", "high_crane", "orbit_left"]
_FAST = [1.01, 1.07, 1.11, 1.03]
_SLOW = [0.80, 0.70, 0.58, 0.62]


def _varied(n=8):
    rows = []
    for i in range(n):
        rows.append(_row(
            camera_preset=_PRESETS[i % 4],
            viewpoint_sequence=[_PRESETS[i % 4],
                                _PRESETS[(i + 1) % 4]],
            techniques=list(_TECH_PAIRS[i % 4]),
            kill_effect=_EFFECTS[i % 5],
            skillshot_color=_COLORS[i % 5],
            speed_ramp_fast=_FAST[i % 4],
            speed_ramp_slow=_SLOW[i % 4],
            distance_band=["close", "mid", "far"][i % 3],
            camera_distance_mult=[0.9, 1.1, 1.3][i % 3],
            pitch_band=["low", "mid", "high"][(i + 1) % 3],
            camera_pitch_deg=[30, 42, 58][(i + 1) % 3],
            height_transition=["rising", "falling", "none"][i % 3],
            tier="hot" if i == n - 1 else "medium",
            skillshot_emphasis=0.5 + 0.05 * (i % 4),
        ))
    return rows


def _analysis():
    curve = [0.25] * 240
    for i, v in enumerate(curve):
        t = i * 0.5
        if 60.0 <= t < 75.0:
            curve[i] = 0.9
        elif t >= 35:
            curve[i] = 0.55
    return {"duration": 120.0, "bpm": 120.0,
            "energy_curve": curve,
            "beats": [round(i * 0.5, 3) for i in range(240)],
            "downbeats": [round(i * 2.0, 3) for i in range(60)]}


def _global(n=8):
    roles = (["intro", "build", "build", "drop", "climax",
              "build", "build", "outro"][:n] if n >= 5
             else ["intro", "climax", "build", "outro"][:n])
    return {
        "mood": "cinematic", "music_start": 10.0,
        "music_duration": 5.0 * n, "kill_order": list(range(n)),
        "kill_order_reasons": [
            {"kill_index": i, "role": roles[i],
             "reason": f"位置{i}の理由"} for i in range(n)],
        "music_interpretation": {"structure": "x",
                                 "climax_time": 30.0,
                                 "drop_time": 25.0,
                                 "energy_arc": "x", "reason": "x"},
        "edit_plan": [{"shot_duration_seconds": 5.0,
                       "pre_kill_seconds": 3.0,
                       "cut_on": "beat", "kill_on": "downbeat",
                       "transition_in": "fade",
                       "transition_seconds": 0.1,
                       "source": "replay"} for _ in range(n)],
        "output_plan": {"fade_in_seconds": 0.5,
                        "fade_out_seconds": 1.0,
                        "bgm_volume": 0.55, "game_volume": 0.9,
                        "beat_pulse": 0.4,
                        "sfx_ducking": "medium", "reason": "x"},
        "total_pass_budget": n + 2,
        "reason": "x",
    }


_KILLS = [{"time": 100.0 + 60 * i, "skillshot": i % 3 == 0,
           "multi_kill_count": 1, "killer": "A", "victim": "B"}
          for i in range(8)]


def _run(side, n=8):
    queue = list(side)
    prompts = []
    logs = []

    def fake_ask(prompt, *args, **kwargs):
        prompts.append(prompt)
        return queue.pop(0)

    with mock.patch.object(ad, "_cache_get",
                           return_value=None), \
            mock.patch.object(ad, "_cache_set"), \
            mock.patch.object(ad, "_unload_ollama"), \
            mock.patch.object(ad, "_ask_ollama",
                              side_effect=fake_ask) as ask:
        plan = ad.ask_ai_master_plan(
            _analysis(), _KILLS[:n],
            {"ai_required": True, "ai_director": True},
            progress=logs.append)
    return plan, ask, logs, prompts


def _bad_shot1(score_kind):
    """Shot-2 candidates against _varied()[0] (orbit_right /
    lens_barrel / viewpoint orbit_right->push_in)."""
    base = _varied(8)[1]
    if score_kind == "pe_and_viewpoint":  # 5 + 5 = 10
        base.update(camera_preset="orbit_right",
                    kill_effect="lens_barrel",
                    viewpoint_sequence=["orbit_right", "push_in"])
    elif score_kind == "pe_only":  # 5
        base.update(camera_preset="orbit_right",
                    kill_effect="lens_barrel")
    elif score_kind == "conflict":  # 10
        base.update(techniques=["aud_skill_duck",
                                "aud_skill_accent"])
    return base


class ScoringTests(unittest.TestCase):
    def test_foundation_appearance_classification_complete(self):
        self.assertEqual(set(ad.FOUNDATION_SYSTEMS),
                         {"camera", "color"})
        self.assertEqual(
            set(ad.APPEARANCE_SYSTEMS),
            {"light", "temporal", "spatial", "lens",
             "transition", "masking", "character_follow",
             "skill_emphasis", "audio"})
        # every TECHNIQUE_SYSTEMS value classified exactly once
        self.assertEqual(set(ad.SYSTEM_CLASSIFICATION),
                         set(ad.TECHNIQUE_SYSTEMS.values()))
        self.assertFalse(set(ad.FOUNDATION_SYSTEMS)
                         & set(ad.APPEARANCE_SYSTEMS))

    def test_metrics_split_foundation_and_appearance(self):
        rows = [_row(techniques=["push_in_cam",
                                 "col_teal_orange"]),
                _row(techniques=["cam_crane_up",
                                 "col_cool_blue"]),
                _row(techniques=["cam_whip_pan", "col_noir"])]
        m = ad.diversity_metrics(rows)
        self.assertEqual(
            m["foundation_system_consecutive"],
            {"camera": 3, "color": 3})
        self.assertEqual(m["foundation_consecutive_max"], 3)
        self.assertEqual(m["appearance_consecutive_max"], 0)
        self.assertEqual(
            set(m["appearance_system_consecutive"]),
            set(ad.APPEARANCE_SYSTEMS))
        # old metrics coexist
        self.assertEqual(m["unique_systems"], 2)
        self.assertIn("system_consecutive", m)

    def test_foundation_repeat_not_scored_appearance_is(self):
        prev = [
            _row(camera_preset="orbit_right",
                 kill_effect="lens_barrel",
                 skillshot_color="gold",
                 viewpoint_sequence=["orbit_right", "push_in"],
                 techniques=["push_in_cam", "col_teal_orange"],
                 distance_band="close",
                 camera_distance_mult=0.9),
            _row(camera_preset="push_in", kill_effect="edge_pop",
                 skillshot_color="cyan",
                 viewpoint_sequence=["push_in", "high_crane"],
                 techniques=["cam_crane_up", "col_cool_blue"],
                 distance_band="mid", camera_distance_mult=1.1,
                 pitch_band="high", camera_pitch_deg=58),
        ]
        cand = _row(camera_preset="high_crane",
                    kill_effect="afterimage",
                    skillshot_color="red",
                    viewpoint_sequence=["high_crane",
                                        "orbit_left"],
                    techniques=["cam_whip_pan", "col_noir"],
                    distance_band="far",
                    camera_distance_mult=1.3,
                    pitch_band="low", camera_pitch_deg=30)
        info = ad.candidate_violation_score(
            prev, cand, total_shots=8, shot_index=2)
        # camera+color 3-in-a-row is foundation: not scored,
        # camera work is never forced out.
        self.assertEqual(info["score"], 0, info)
        # appearance (light) 3-in-a-row is scored by name.
        for r in prev:
            r["techniques"] = ["push_in_cam", "fx_glow_soft"]
        cand["techniques"] = ["cam_whip_pan", "fx_light_streak"]
        info = ad.candidate_violation_score(
            prev, cand, total_shots=8, shot_index=2)
        self.assertIn("appearance_system_3inrow:light",
                      info["violation_names"])
        self.assertFalse(any("camera" in name for name in
                             info["violation_names"]))

    def test_sweep_quota_scores_worse_than_non_sweep(self):
        prev = []
        for i in range(4):
            prev.append(_row(
                camera_preset=_PRESETS[i % 4],
                kill_effect=_EFFECTS[i % 5],
                skillshot_color=_COLORS[i % 5],
                viewpoint_sequence=[_PRESETS[i % 4],
                                    _PRESETS[(i + 1) % 4]],
                techniques=(["cam_orbit_sweep", "fx_edge_pop"]
                            if i < 3 else
                            ["push_in_cam", "fx_lens_barrel"]),
                distance_band=["close", "mid", "far"][i % 3],
                camera_distance_mult=[0.9, 1.1, 1.3][i % 3],
                pitch_band=["low", "mid", "high"][i % 3],
                camera_pitch_deg=[30, 42, 58][i % 3],
                speed_ramp_fast=_FAST[i % 4],
                speed_ramp_slow=_SLOW[i % 4]))
        common = dict(camera_preset="orbit_left",
                      kill_effect="radial_blur",
                      skillshot_color="orange",
                      viewpoint_sequence=["orbit_left",
                                          "orbit_right"],
                      distance_band="mid",
                      camera_distance_mult=1.1,
                      pitch_band="low", camera_pitch_deg=30)
        sweep = _row(techniques=["cam_orbit_sweep",
                                 "tr_dissolve"], **common)
        other = _row(techniques=["cam_crane_up",
                                 "tr_dissolve"], **common)
        s_sweep = ad.candidate_violation_score(
            prev, sweep, total_shots=10, shot_index=4)
        s_other = ad.candidate_violation_score(
            prev, other, total_shots=10, shot_index=4)
        self.assertIn("cam_orbit_sweep_quota:4/10",
                      s_sweep["violation_names"])
        self.assertEqual(s_sweep["score"] - s_other["score"],
                         ad.VIOLATION_WEIGHTS[
                             "cam_orbit_sweep_quota"])

    def test_conflict_energy_dominance_and_shortfall(self):
        conflict = ad.candidate_violation_score(
            [], _row(techniques=["aud_skill_duck",
                                 "aud_skill_accent"]),
            total_shots=8, shot_index=0)
        self.assertEqual(conflict["score"], 10)
        energy = ad.candidate_violation_score(
            [], _row(tier="quiet", skillshot_emphasis=0.2),
            total_shots=8, shot_index=0,
            energy_context={"section_key": "climax",
                            "energy_at": 0.9})
        self.assertTrue(any(n.startswith("energy_misalignment")
                            for n in energy["violation_names"]))
        prev = [_row(techniques=["fx_edge_pop", "tr_dissolve"],
                     camera_preset=_PRESETS[i % 4],
                     kill_effect=_EFFECTS[i % 5],
                     skillshot_color=_COLORS[i % 5],
                     viewpoint_sequence=[_PRESETS[i % 4],
                                         _PRESETS[(i + 1) % 4]])
                for i in range(4)]
        dom = ad.candidate_violation_score(
            prev, _row(techniques=["fx_edge_pop", "spd_slow_kill"],
                       camera_preset="orbit_left",
                       kill_effect="radial_blur",
                       skillshot_color="orange",
                       viewpoint_sequence=["orbit_left",
                                           "orbit_right"]),
            total_shots=8, shot_index=4)
        self.assertTrue(any(
            n.startswith("technique_id_dominance:fx_edge_pop")
            for n in dom["violation_names"]), dom)
        # final shot: unique-systems shortfall is charged per
        # missing kind; adding new systems reduces it.
        prev7 = [_row(techniques=["push_in_cam",
                                  "col_teal_orange"],
                      camera_preset=_PRESETS[i % 4],
                      kill_effect=_EFFECTS[i % 5],
                      skillshot_color=_COLORS[i % 5],
                      viewpoint_sequence=[_PRESETS[i % 4],
                                          _PRESETS[(i + 1) % 4]],
                      distance_band=["close", "mid", "far"][i % 3],
                      camera_distance_mult=[0.9, 1.1, 1.3][i % 3],
                      pitch_band=["low", "mid", "high"][i % 3],
                      camera_pitch_deg=[30, 42, 58][i % 3],
                      speed_ramp_fast=_FAST[i % 4],
                      speed_ramp_slow=_SLOW[i % 4])
                 for i in range(7)]
        final = _row(techniques=["cam_crane_up", "col_noir"],
                     camera_preset="orbit_left",
                     kill_effect="radial_blur",
                     skillshot_color="orange",
                     viewpoint_sequence=["orbit_left",
                                         "orbit_right"],
                     speed_ramp_fast=1.11, speed_ramp_slow=0.58)
        short = ad.candidate_violation_score(
            prev7, final, total_shots=8, shot_index=7)
        self.assertTrue(any(
            n.startswith(
                "projected_unique_systems_shortfall")
            for n in short["violation_names"]), short)
        richer = dict(final, techniques=["fx_glow_soft",
                                         "tr_dissolve",
                                         "aud_impact_duck",
                                         "fx_edge_pop"])
        self.assertLess(
            ad.candidate_violation_score(
                prev7, richer, total_shots=8,
                shot_index=7)["score"],
            short["score"])

    def test_no_mutation_and_tie_break(self):
        prev = _varied(3)
        cand = _bad_shot1("pe_and_viewpoint")
        prev_snap = copy.deepcopy(prev)
        cand_snap = copy.deepcopy(cand)
        info = ad.candidate_violation_score(
            prev, cand, total_shots=8, shot_index=3,
            energy_context={"section_key": "mid",
                            "energy_at": 0.5})
        ad.diversity_correction_hint(prev, cand, info, 8, 3)
        self.assertEqual(prev, prev_snap)
        self.assertEqual(cand, cand_snap)
        # lower score, then earlier attempt, then lower raw
        records = [
            {"attempt": 2, "score": 5, "raw_count": 1},
            {"attempt": 1, "score": 5, "raw_count": 9},
            {"attempt": 0, "score": 8, "raw_count": 1},
        ]
        self.assertEqual(
            ad.choose_best_candidate(records)["attempt"], 1)
        records.append({"attempt": 2, "score": 4,
                        "raw_count": 7})
        self.assertEqual(
            ad.choose_best_candidate(records)["score"], 4)
        self.assertIsNone(ad.choose_best_candidate([]))

    def test_correction_hint_names_bans_and_needs(self):
        prev = [_row(techniques=["cam_orbit_sweep",
                                 "fx_edge_pop"],
                     camera_preset=_PRESETS[i % 4],
                     kill_effect="flash",
                     skillshot_color="cyan",
                     viewpoint_sequence=[_PRESETS[i % 4],
                                         _PRESETS[(i + 1) % 4]])
                for i in range(3)]
        cand = _row(techniques=["cam_orbit_sweep",
                                "fx_glow_soft"],
                    camera_preset="orbit_left",
                    kill_effect="flash", skillshot_color="cyan",
                    viewpoint_sequence=["orbit_left",
                                        "orbit_right"])
        info = ad.candidate_violation_score(
            prev, cand, total_shots=10, shot_index=3)
        hint = ad.diversity_correction_hint(
            prev, cand, info, 10, 3)
        for token in ("cam_orbit_sweepは使用禁止",
                      "3割上限=3回", "既に3回",
                      "fx_edge_pop",  # previous technique id
                      "kill_effect=flashは3連続",
                      "skillshot_color=cyanは3連続",
                      "未使用系統", "unique_systems",
                      "kill_effectは現在1種",
                      "プログラムは差し替えない"):
            self.assertIn(token, hint)


class AskFlowTests(unittest.TestCase):
    def test_zero_violation_accepted_immediately(self):
        side = [_global()] + [{"shots": [r]}
                              for r in _varied(8)]
        plan, ask, logs, _prompts = _run(side)
        self.assertIsNotNone(plan)
        self.assertEqual(ask.call_count, 9)  # no extra inference
        sel = plan["diversity_selection"]
        self.assertEqual(len(sel), 8)
        self.assertTrue(all(s["mode"] == "zero"
                            and s["candidates"] == 1
                            and s["chosen_attempt"] == 0
                            and s["score"] == 0 for s in sel))
        joined = "\n".join(logs)
        self.assertIn("[DIVERSITY-SELECT] shot-001", joined)
        self.assertIn("[DIVERSITY] assembled metrics=", joined)
        self.assertIn("foundation_consecutive=", joined)
        self.assertIn("appearance_consecutive=", joined)

    def test_retry_answer_is_checked_too(self):
        rows = _varied(8)
        side = ([_global(), {"shots": [rows[0]]},
                 {"shots": [_bad_shot1("pe_and_viewpoint")]},
                 {"shots": [_bad_shot1("pe_only")]},
                 {"shots": [rows[1]]}]
                + [{"shots": [r]} for r in rows[2:]])
        plan, ask, logs, prompts = _run(side)
        self.assertIsNotNone(plan)
        # shot-2 took all 3 attempts: the retry answer (score 5)
        # was rechecked, not accepted as before fix128.
        self.assertEqual(ask.call_count, 11)
        sel = plan["diversity_selection"][1]
        self.assertEqual(sel["candidates"], 3)
        self.assertEqual(sel["chosen_attempt"], 2)
        self.assertEqual(sel["mode"], "zero")
        joined = "\n".join(logs)
        self.assertIn("shot-002 attempt=0 score=10", joined)
        self.assertIn("shot-002 attempt=1 score=5", joined)
        # correction prompts name the concrete bans
        self.assertIn("viewpoint_sequence="
                      "['orbit_right', 'push_in']は禁止",
                      prompts[3])
        self.assertIn("camera_preset=orbit_rightと"
                      "kill_effect=lens_barrelの組み合わせは"
                      "前ショットと同じため禁止", prompts[4])

    def test_least_violating_candidate_chosen_unmutated(self):
        rows = _varied(8)
        best = _bad_shot1("pe_only")
        best_snap = copy.deepcopy(best)
        side = ([_global(), {"shots": [rows[0]]},
                 {"shots": [_bad_shot1("pe_and_viewpoint")]},
                 {"shots": [best]},
                 {"shots": [_bad_shot1("conflict")]}]
                + [{"shots": [r]} for r in rows[2:]])
        plan, ask, logs, _prompts = _run(side)
        self.assertIsNotNone(plan)  # completion-first, no stop
        self.assertEqual(ask.call_count, 11)
        sel = plan["diversity_selection"][1]
        self.assertEqual(
            (sel["candidates"], sel["chosen_attempt"],
             sel["score"], sel["mode"]),
            (3, 1, 5, "best-of-N"))
        # chosen AI row kept exactly; original answer unmutated
        self.assertEqual(best, best_snap)
        chosen = plan["shots"][1]
        for field in ("camera_preset", "kill_effect",
                      "techniques", "viewpoint_sequence",
                      "skillshot_color"):
            self.assertEqual(chosen[field], best_snap[field])
        self.assertNotIn("diversity_selection", chosen)
        # selection info reaches direction JSON via ai_master
        shot_plan = {"shots": [{} for _ in range(8)]}
        ad.apply_master_shots(shot_plan, plan)
        self.assertEqual(
            shot_plan["ai_master"]["diversity_selection"][1]
            ["chosen_attempt"], 1)

    def test_valid_candidate_survives_later_invalid_attempts(self):
        rows = _varied(8)
        invalid = {"camera_preset": "push_in"}
        side = ([_global(), {"shots": [rows[0]]},
                 {"shots": [_bad_shot1("pe_only")]},
                 {"shots": [dict(invalid)]},
                 {"shots": [dict(invalid)]}]
                + [{"shots": [r]} for r in rows[2:]])
        plan, _ask, _logs, _prompts = _run(side)
        self.assertIsNotNone(plan)
        sel = plan["diversity_selection"][1]
        self.assertEqual((sel["candidates"],
                          sel["chosen_attempt"], sel["mode"]),
                         (1, 0, "best-of-N"))

    def test_all_violating_still_completes_with_warn(self):
        row = _varied(4)[0]
        row.update(techniques=["aud_skill_duck",
                               "aud_skill_accent"], tier="hot")
        side = [_global(4)] + [{"shots": [copy.deepcopy(row)]}
                               for _ in range(12)]
        plan, ask, logs, _prompts = _run(side, n=4)
        self.assertIsNotNone(plan)
        self.assertEqual(ask.call_count, 13)  # 1 + 4 shots x 3
        self.assertTrue(all(
            s["mode"] == "best-of-N" and s["candidates"] == 3
            and s["chosen_attempt"] == 0  # tie -> earlier
            for s in plan["diversity_selection"]))
        joined = "\n".join(logs)
        self.assertIn("WARN diversity shortfall", joined)
        self.assertIn("[DIVERSITY] assembled metrics=", joined)
        self.assertIn("selection=", joined)


class CacheAndCarryTests(unittest.TestCase):
    def test_selection_policy_in_cache_key_version_kept(self):
        self.assertEqual(ad.CACHE_VERSION, 17)
        plan = {"master": {"duration": 120.0}}
        key = ad._cache_key(plan)
        with mock.patch.object(
                ad, "DIVERSITY_SELECTION_POLICY", "other"):
            self.assertNotEqual(ad._cache_key(plan), key)

    def test_absent_selection_handled_gracefully(self):
        result = _global()
        result["shots"] = _varied(8)
        plan = ad.validate_master_plan(
            result, _analysis(), _KILLS, {})
        self.assertIsNone(plan["diversity_selection"])
        shot_plan = {"shots": [{} for _ in range(8)]}
        ad.apply_master_shots(shot_plan, plan)
        self.assertIsNone(
            shot_plan["ai_master"]["diversity_selection"])
        result["diversity_selection"] = [{
            "shot_id": "shot-001", "shot_index": 0,
            "candidates": 3, "chosen_attempt": 1, "score": 5,
            "raw_count": 1, "mode": "best-of-N",
            "violations": ["same_preset_effect:x/y"],
            "junk": object()}]
        plan = ad.validate_master_plan(
            result, _analysis(), _KILLS, {})
        self.assertEqual(
            plan["diversity_selection"][0]["chosen_attempt"], 1)
        self.assertNotIn("junk", plan["diversity_selection"][0])


if __name__ == "__main__":
    unittest.main()
