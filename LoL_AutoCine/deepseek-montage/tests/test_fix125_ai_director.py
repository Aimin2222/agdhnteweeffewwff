"""fix125: system diversity gates, energy alignment,
kill_order reasons, speed variation, prompt shortening.

montage_17 evidence behind this: cam_orbit_sweep 13/13,
col_teal_orange 11/13, yet the old gates only checked
unique systems / single-system repeat / light-heavy-with-
few-systems.  Energy context reached the per-shot prompt
(section/energy/trend/climax seconds) but had no machine
keys, no climax distance in beats and no staging gate.
kill_order had to list every kill but carried no per-kill
role/reason.  Speeds had prompt bands but no flatness gate.
Per-shot prompts repeated the full style doc + catalog and
the correction prompt re-appended all 114 technique ids.
"""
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


def _analysis(climax_curve_at=60.0):
    curve = [0.25] * 240
    for i, v in enumerate(curve):
        t = i * 0.5
        if climax_curve_at <= t < climax_curve_at + 15:
            curve[i] = 0.9
        elif t >= 35:
            curve[i] = 0.55
    return {"duration": 120.0, "bpm": 120.0,
            "energy_curve": curve,
            "beats": [round(i * 0.5, 3) for i in range(240)],
            "downbeats": [round(i * 2.0, 3) for i in range(60)]}


def _global(n=8, reasons=True):
    roles = ["intro", "build", "build", "drop", "climax",
              "build", "build", "outro"][:n]
    g = {
        "mood": "cinematic", "music_start": 10.0,
        "music_duration": 5.0 * n, "kill_order": list(range(n)),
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
    if reasons:
        g["kill_order_reasons"] = [
            {"kill_index": i, "role": roles[i],
             "reason": f"位置{i}の理由"} for i in range(n)]
    return g


_KILLS = [{"time": 100.0 + 60 * i, "skillshot": i % 3 == 0,
           "multi_kill_count": 1, "killer": "A", "victim": "B"}
          for i in range(8)]


class SystemDiversityTests(unittest.TestCase):
    def test_biased_plan_fires_all_named_gates(self):
        rows = [_row(techniques=["cam_orbit_sweep", "flash"],
                     kill_effect="flash",
                     skillshot_color="cyan",
                     speed_ramp_fast=1.0, speed_ramp_slow=0.8)
                for _ in range(13)]
        problems = ad.system_diversity_problems(rows)
        joined = " ".join(problems)
        for name in ("unique_systems<4",
                     "system_consecutive_max>2:camera",
                     "light_ratio>0.5",
                     "cam_orbit_sweep_ratio>0.3",
                     "technique_id_dominant:cam_orbit_sweep",
                     "kill_effect_unique<3",
                     "skillshot_color_unique<2",
                     "speed_fast_variation_low",
                     "speed_slow_variation_low"):
            self.assertIn(name, joined)

    def test_varied_plan_passes(self):
        self.assertEqual(ad.system_diversity_problems(_varied()), [])
        m = ad.diversity_metrics(_varied())
        self.assertGreaterEqual(m["unique_systems"], 4)
        self.assertLessEqual(m["system_consecutive_max"], 2)
        self.assertLessEqual(m["light_ratio"], 0.5)
        self.assertLessEqual(m["cam_orbit_sweep_ratio"], 0.3)

    def test_light_ratio_pure_gate(self):
        # >0.5 light but 4 kill-effect systems: the old gate
        # (light-heavy AND <3 systems) stayed silent.
        effects = ["flash", "bloom_burst", "light_streak",
                   "flash", "edge_pop", "afterimage"]
        rows = _varied(6)
        for r, e in zip(rows, effects):
            r["kill_effect"] = e
        self.assertIn("light_ratio>0.5",
                      " ".join(ad.system_diversity_problems(rows)))

    def test_speed_variation_not_flat_when_ranged(self):
        rows = _varied(8)
        for r in rows:  # all within 1.0+-0.1 but real range
            r["speed_ramp_fast"] = 1.0
        rows[0]["speed_ramp_fast"] = 1.09
        problems = ad.system_diversity_problems(rows)
        self.assertFalse(any("speed_fast" in p for p in problems))


class EnergyContextTests(unittest.TestCase):
    def test_context_machine_keys_and_beats(self):
        ctx = ad.shot_music_context(_analysis(), _global(), 4, 8)
        for key in ("section_key", "energy_at", "energy_trend",
                    "climax_distance_beats"):
            self.assertIn(key, ctx)
        self.assertEqual(ctx["energy_at"], ctx["energy"])
        # kill at 10 + 4*5 + 3 = 33s, climax 30s, bpm120
        self.assertAlmostEqual(ctx["climax_distance_s"], -3.0)
        self.assertAlmostEqual(ctx["climax_distance_beats"], -6.0)

    def test_prompt_carries_energy_tokens(self):
        prompt = ad.build_shot_prompt(
            _global(), _KILLS, 4, [], analysis=_analysis())
        for token in ("section_key=", "energy_at=",
                      "energy_trend=", "climax_distance_beats=",
                      "spd_ramp_down", "spd_slow_kill",
                      "系統多様性必須", "エネルギー整合必須"):
            self.assertIn(token, prompt)

    def test_music_change_moves_context(self):
        g = _global()
        a1 = _analysis(climax_curve_at=60.0)
        a2 = _analysis(climax_curve_at=15.0)
        c1 = [ad.shot_music_context(a1, g, i, 8) for i in range(8)]
        c2 = [ad.shot_music_context(a2, g, i, 8) for i in range(8)]
        self.assertNotEqual([c["energy_at"] for c in c1],
                            [c["energy_at"] for c in c2])
        steps = ad.music_change_verification_steps()
        self.assertTrue(any("8.3ms" in s for s in steps))
        self.assertTrue(any("climax_distance_beats" in s
                            for s in steps))

    def test_alignment_gates(self):
        shots = [_row(tier="quiet", skillshot_emphasis=0.2),
                 _row(tier="hot", skillshot_emphasis=0.95),
                 _row(tier="medium")]
        ctxs = [{"section_key": "climax", "energy_at": 0.9},
                {"section_key": "quiet", "energy_at": 0.2},
                {"section_key": "outro", "energy_at": 0.5}]
        joined = " ".join(
            ad.energy_alignment_problems(shots, ctxs))
        self.assertIn("energy_climax_low", joined)
        self.assertIn("energy_quiet_overheated", joined)
        self.assertIn("finale_not_hot", joined)

    def test_corr_negative_gate_and_pearson(self):
        self.assertAlmostEqual(
            ad.pearson_corr([(0, 0), (1, 1), (2, 2)]), 1.0)
        self.assertIsNone(ad.pearson_corr([(0, 0), (1, 1)]))
        shots = [_row(tier="hot", skillshot_emphasis=0.9,
                      camera_distance_mult=0.8),
                 _row(tier="medium", skillshot_emphasis=0.6,
                      camera_distance_mult=1.0),
                 _row(tier="medium", skillshot_emphasis=0.4,
                      camera_distance_mult=1.2),
                 _row(tier="quiet", skillshot_emphasis=0.1,
                      camera_distance_mult=1.35)]
        ctxs = [{"section_key": "mid", "energy_at": e}
                for e in (0.1, 0.4, 0.7, 0.95)]
        self.assertIn(
            "energy_intensity_corr_negative",
            " ".join(ad.energy_alignment_problems(shots, ctxs)))


class KillOrderReasonTests(unittest.TestCase):
    def test_valid_reasons_pass(self):
        self.assertEqual(
            ad.kill_order_reason_problems(_global(), 8), [])
        self.assertEqual(ad.missing_master_fields(_global(), 8), [])

    def test_missing_and_invalid_reasons_named(self):
        self.assertTrue(ad.kill_order_reason_problems(
            _global(reasons=False), 8))
        self.assertTrue(any(
            "kill_order_reasons" in m
            for m in ad.missing_master_fields(
                _global(reasons=False), 8)))
        bad = _global()
        bad["kill_order_reasons"][0]["role"] = "build"
        bad["kill_order_reasons"][4]["role"] = "build"
        bad["kill_order_reasons"][1]["reason"] = ""
        bad["kill_order_reasons"][2]["kill_index"] = 99
        joined = " ".join(ad.kill_order_reason_problems(bad, 8))
        for name in ("role!=intro", "no_climax", "[1].reason",
                     "[2].kill_index"):
            self.assertIn(name, joined)

    def test_global_prompt_and_plan_carry_reasons(self):
        prompt = ad.build_global_prompt(_analysis(), _KILLS, {})
        self.assertIn("kill_order_reasons", prompt)
        self.assertIn("intro|build|drop|climax|outro", prompt)
        result = _global()
        result["shots"] = _varied(8)
        plan = ad.validate_master_plan(
            result, _analysis(), _KILLS, {})
        self.assertEqual(
            [r["role"] for r in plan["kill_order_reasons"]],
            ["intro", "build", "build", "drop", "climax",
             "build", "build", "outro"])
        shot_plan = {"shots": [{} for _ in range(8)]}
        ad.apply_master_shots(shot_plan, plan)
        self.assertEqual(
            len(shot_plan["ai_master"]["kill_order_reasons"]), 8)


class PromptShorteningTests(unittest.TestCase):
    def test_compact_keeps_every_id_and_rule_word(self):
        for tid in ad.VALID_TECHNIQUES:
            self.assertIn(tid, ad.TECHNIQUE_CATALOG_COMPACT)
        self.assertLess(len(ad.TECHNIQUE_CATALOG_COMPACT),
                        len(ad.TECHNIQUE_CATALOG))
        self.assertLess(len(ad.JANETTO_STYLE_DOC_COMPACT),
                        len(ad.JANETTO_STYLE_DOC))
        prompt = ad.build_shot_prompt(
            _global(), _KILLS, 1, [], analysis=_analysis())
        for word in ("Premiere", "DaVinci Resolve", "lolnam",
                     "実行不可", "音楽文脈", "セクション=",
                     "エネルギー=", "緩急"):
            self.assertIn(word, prompt)
        stats = ad.prompt_stats(prompt)
        self.assertEqual(stats["chars"], len(prompt))
        self.assertGreater(stats["lines"], 10)


class AskFlowTests(unittest.TestCase):
    def _run(self, side):
        logs = []
        with mock.patch.object(ad, "_cache_get",
                               return_value=None), \
                mock.patch.object(ad, "_cache_set"), \
                mock.patch.object(ad, "_unload_ollama"), \
                mock.patch.object(ad, "_ask_ollama",
                                  side_effect=side) as ask:
            plan = ad.ask_ai_master_plan(
                _analysis(), _KILLS,
                {"ai_required": True, "ai_director": True},
                progress=logs.append)
        return plan, ask, logs

    def test_full_flow_logs_metrics_and_corr(self):
        side = [_global()] + [{"shots": [r]} for r in _varied(8)]
        plan, ask, logs = self._run(side)
        self.assertIsNotNone(plan)
        self.assertEqual(ask.call_count, 9)  # 1 global + 8 shots
        joined = "\n".join(logs)
        for token in ("[AI-PROMPT] phase=global",
                      "[AI-PROMPT] phase=shot-001",
                      "kill_order_roles=",
                      "[DIVERSITY] metrics=",
                      "corr(energy,intensity)=",
                      "section_key=", "climax_distance_beats="):
            self.assertIn(token, joined)
        self.assertEqual(len(plan["kill_order_reasons"]), 8)

    def test_missing_reasons_get_correction_retry(self):
        side = [_global(reasons=False), _global()] + \
            [{"shots": [r]} for r in _varied(8)]
        plan, ask, logs = self._run(side)
        self.assertIsNotNone(plan)
        self.assertEqual(ask.call_count, 10)  # +1 correction
        self.assertIn("kill_order_reasons", "\n".join(logs))


if __name__ == "__main__":
    unittest.main()
