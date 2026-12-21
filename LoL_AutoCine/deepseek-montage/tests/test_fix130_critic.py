# -*- coding: utf-8 -*-
"""fix130 critic-side: reselect empty-answer fix + removal.

montage_26: reselect 0/12, every answer an empty techniques
array (schema had no minItems), no correction re-ask, raw answer
never logged, add-only (fx_radial_blur could not be removed),
vividness=3 on 7/9 shots.  Now: schema minItems=1/maxItems=2 +
removed_techniques (max 2), one correction re-ask naming the
problem with 8-12 described different-system candidates (the AI
still chooses; the program never picks), raw answer logged,
removal validated/applied, vividness<=3 trigger logged,
reselect temperature 0.6 (evaluation stays 0.2), and any
failure after the re-ask keeps the original shot.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from montage_studio import video_critic as vc


def _shot(sid="shot-001", **kw):
    base = {
        "shot_id": sid,
        "start": 8.0, "end": 12.0, "anchor_time": 10.0,
        "output_start": 0.0, "output_end": 4.0,
        "ai_tier": "climax", "skillshot": True,
        "is_finale": False,
        # color + camera systems
        "ai_techniques": ["col_teal_orange", "cam_orbit_sweep"],
        "ai_contrast": 1.0, "ai_saturation": 1.1,
        "ai_bloom_opacity": 0.2, "ai_shake": 0.5,
        "ai_punch": 0.1,
    }
    base.update(kw)
    return base


CFG = {"critic_enabled": True, "vlm_model": "qwen3-vl:4b",
       "vlm_url": "http://127.0.0.1:11434", "vlm_timeout": 5}
EVAL = {"vividness": 3, "color_harmony": 5, "motion_energy": 5,
        "adjustments": [], "reason": "地味"}


def _apply(answers, shot=None, evaluation=None):
    """apply_critic_reselect with a mocked _ask_vlm.

    answers: single answer dict, or list for side_effect sequence.
    Returns (shot, diag, evaluations, ask_mock, logs).
    """
    shot = shot or _shot()
    plan = {"shots": [shot]}
    evaluations = {shot["shot_id"]: dict(evaluation or EVAL)}
    logs = []
    if isinstance(answers, list):
        ask_kwargs = {"side_effect": answers}
    else:
        ask_kwargs = {"return_value": answers}
    with mock.patch.object(vc, "_ask_vlm", **ask_kwargs) as ask:
        out, diag = vc.apply_critic_reselect(
            plan, evaluations, dict(CFG), progress=logs.append)
    return out["shots"][0], diag, evaluations, ask, logs


class SchemaTest(unittest.TestCase):
    def test_schema_min_max_and_removed(self):
        props = vc._RESELECT_SCHEMA["properties"]
        self.assertEqual(props["techniques"]["minItems"], 1)
        self.assertEqual(props["techniques"]["maxItems"], 2)
        self.assertEqual(
            props["removed_techniques"]["maxItems"], 2)
        self.assertIn("techniques", vc._RESELECT_SCHEMA["required"])
        # removed_techniques stays optional: old answers parse
        self.assertNotIn(
            "removed_techniques", vc._RESELECT_SCHEMA["required"])
        self.assertEqual(vc.RESELECT_MAX_ADDED, 2)
        self.assertEqual(vc.RESELECT_MAX_REMOVED, 2)


class ReaskTest(unittest.TestCase):
    def test_empty_then_reask_success(self):
        shot, diag, evaluations, ask, logs = _apply([
            {"techniques": [], "reason": "なし"},
            {"techniques": ["fx_speed_lines"], "reason": "派手に"}])
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep",
             "fx_speed_lines"])
        self.assertTrue(shot["critic_boosted"])
        self.assertTrue(shot["critic_reselected"])
        self.assertEqual(diag["reselect_succeeded"], 1)
        outcome = evaluations["shot-001"]["reselect"]
        self.assertEqual(outcome["attempts"], 2)
        self.assertTrue(outcome["reasked"])
        # re-ask prompt names the problem, forbids empty, and
        # presents candidates; both calls run at temperature 0.6
        reask_prompt = ask.call_args_list[1][0][0]
        self.assertIn("empty_techniques", reask_prompt)
        self.assertIn("空配列", reask_prompt)
        self.assertIn("必ず1-2個返せ、空配列不可", reask_prompt)
        self.assertIn("候補:", reask_prompt)
        for call in ask.call_args_list:
            self.assertEqual(call[1]["temperature"], 0.6)
            self.assertEqual(call[1]["schema"], vc._RESELECT_SCHEMA)
        # first prompt also carries the rule + candidates + removal
        first_prompt = ask.call_args_list[0][0][0]
        self.assertIn("必ず1-2個返せ、空配列不可", first_prompt)
        self.assertIn("removed_techniques", first_prompt)
        self.assertIn("col_teal_orange(color)", first_prompt)
        # raw answers logged (empty array visible as such)
        raw_logs = [m for m in logs if "reselect raw=" in m]
        self.assertEqual(len(raw_logs), 2)
        self.assertIn('"techniques": []', raw_logs[0])
        self.assertIn("fx_speed_lines", raw_logs[1])

    def test_empty_then_empty_keeps_original(self):
        before = copy.deepcopy(_shot())
        shot, diag, evaluations, ask, logs = _apply([
            {"techniques": [], "reason": "なし"},
            {"techniques": [], "reason": "やっぱりなし"}])
        self.assertEqual(ask.call_count, 2)  # exactly one re-ask
        self.assertEqual(shot["ai_techniques"],
                         before["ai_techniques"])
        self.assertNotIn("critic_reselected", shot)
        self.assertNotIn("critic_boosted", shot)
        self.assertEqual(diag["reselect_succeeded"], 0)
        self.assertEqual(diag["reselect_failed"], 1)
        outcome = evaluations["shot-001"]["reselect"]
        self.assertIn("empty_techniques", outcome["error"])
        self.assertIn("after re-ask", outcome["error"])
        self.assertTrue(
            any("keeping original" in m for m in logs))

    def test_missing_key_distinguished_from_empty(self):
        shot, _diag, evaluations, ask, logs = _apply([
            {"reason": "キーなし"},
            {"techniques": ["fx_speed_lines"], "reason": "ok"}])
        self.assertEqual(ask.call_count, 2)
        reask_prompt = ask.call_args_list[1][0][0]
        self.assertIn("missing_techniques_key", reask_prompt)
        raw_logs = [m for m in logs if "reselect raw=" in m]
        self.assertIn("キーなし", raw_logs[0])
        self.assertNotIn('"techniques"', raw_logs[0])
        self.assertEqual(
            shot["ai_techniques"][-1], "fx_speed_lines")
        self.assertTrue(
            evaluations["shot-001"]["reselect"]["succeeded"])

    def test_invalid_id_rejected_after_reask(self):
        shot, diag, evaluations, ask, _logs = _apply(
            {"techniques": ["fx_does_not_exist"], "reason": "x"})
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep"])
        self.assertNotIn("critic_reselected", shot)
        self.assertEqual(diag["reselect_failed"], 1)
        self.assertIn(
            "unknown_technique",
            evaluations["shot-001"]["reselect"]["error"])

    def test_timeout_not_reasked_original_kept(self):
        shot, diag, evaluations, ask, _logs = _apply(
            [TimeoutError("timed out")])
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep"])
        self.assertEqual(diag["reselect_failed"], 1)
        self.assertIn(
            "TimeoutError",
            evaluations["shot-001"]["reselect"]["error"])

    def test_old_response_without_removed_still_parses(self):
        shot, diag, _ev, ask, _logs = _apply(
            {"techniques": ["fx_speed_lines"], "reason": "旧形式"})
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(diag["reselect_succeeded"], 1)
        self.assertEqual(shot["critic_reselect"]["removed"], [])


class RemovalTest(unittest.TestCase):
    def test_removal_applied_and_logged(self):
        shot_in = _shot(ai_techniques=[
            "fx_radial_blur", "col_teal_orange"])
        shot, diag, evaluations, _ask, logs = _apply(
            {"techniques": ["fx_speed_lines"],
             "removed_techniques": ["fx_radial_blur"],
             "reason": "ぼやけるので外して線を足す"},
            shot=shot_in)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "fx_speed_lines"])
        self.assertTrue(shot["critic_boosted"])
        self.assertTrue(shot["critic_reselected"])
        self.assertEqual(
            shot["critic_reselect"]["removed"], ["fx_radial_blur"])
        self.assertEqual(
            shot["critic_reselect"]["added"], ["fx_speed_lines"])
        outcome = evaluations["shot-001"]["reselect"]
        self.assertEqual(outcome["removed"], ["fx_radial_blur"])
        self.assertTrue(any(
            "+['fx_speed_lines'] -['fx_radial_blur']" in m
            for m in logs))

    def test_removal_frees_its_system_for_swap(self):
        # fx_radial_blur and fx_edge_pop are both spatial; the
        # swap is legal only because the removal frees spatial.
        shot_in = _shot(ai_techniques=[
            "fx_radial_blur", "col_teal_orange"])
        shot, diag, _ev, _ask, _logs = _apply(
            {"techniques": ["fx_edge_pop"],
             "removed_techniques": ["fx_radial_blur"],
             "reason": "放射ブラーを輪郭強調に交換"},
            shot=shot_in)
        self.assertEqual(diag["reselect_succeeded"], 1)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "fx_edge_pop"])

    def test_removal_not_on_shot_rejected(self):
        shot, diag, evaluations, ask, _logs = _apply(
            {"techniques": ["fx_speed_lines"],
             "removed_techniques": ["fx_radial_blur"],
             "reason": "付いていないものを外す"})
        self.assertEqual(ask.call_count, 2)  # re-ask, still bad
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep"])
        self.assertNotIn("critic_reselected", shot)
        self.assertEqual(diag["reselect_failed"], 1)
        self.assertIn(
            "remove_not_on_shot",
            evaluations["shot-001"]["reselect"]["error"])

    def test_removal_validation_units(self):
        systems, conflicts = vc._technique_catalog()
        current = ["fx_radial_blur", "col_teal_orange",
                   "cam_orbit_sweep"]
        cases = [
            # (added, removed, expected error prefix)
            (["fx_speed_lines"],
             ["fx_radial_blur", "col_teal_orange",
              "cam_orbit_sweep"], "too_many_removed"),
            (["fx_radial_blur"], ["fx_radial_blur"],
             "removed_and_added"),
            (["fx_speed_lines"],
             ["fx_radial_blur", "fx_radial_blur"],
             "duplicate_removed"),
            ([], ["fx_radial_blur"], "empty_techniques"),
            (["fx_speed_lines", "spd_slow_kill",
              "fx_mosaic_character"], [], "too_many_techniques"),
        ]
        for added, removed, prefix in cases:
            with self.subTest(error=prefix):
                got_added, got_removed, error = \
                    vc._validate_reselect(
                        added, removed, current, systems, conflicts)
                self.assertIsNone(got_added)
                self.assertIsNone(got_removed)
                self.assertTrue(error.startswith(prefix), error)


class CandidateTest(unittest.TestCase):
    def test_candidates_different_system_8_to_12_described(self):
        systems, conflicts = vc._technique_catalog()
        current = ["col_teal_orange", "cam_orbit_sweep"]
        candidates = vc.build_reselect_candidates(
            current, systems, conflicts)
        self.assertGreaterEqual(len(candidates), 8)
        self.assertLessEqual(len(candidates), 12)
        current_systems = {systems[t] for t in current}
        ids = [c["id"] for c in candidates]
        self.assertEqual(len(ids), len(set(ids)))
        for cand in candidates:
            self.assertNotIn(cand["id"], current)
            self.assertNotIn(cand["system"], current_systems)
            self.assertEqual(cand["system"], systems[cand["id"]])
            self.assertTrue(cand["description"].strip())
        # spans several systems, not one family
        self.assertGreaterEqual(
            len({c["system"] for c in candidates}), 5)
        # no conflict pair among candidates / against current
        chosen = set(ids) | set(current)
        for a, b in conflicts:
            self.assertFalse(
                a in chosen and b in chosen
                and (a in ids or b in ids), (a, b))

    def test_candidates_exclude_conflicts_and_use_descriptions(self):
        # Synthetic catalog incl. fix130 new ids; descriptions
        # dict missing some ids must fall back, not crash.
        systems = {
            "col_teal_orange": "color",
            "shake_translate_x": "shake",
            "shake_bass_pulse": "shake",
            "fx_rgb_split": "fx",
            "fx_halation": "light",
            "fx_afterimage": "temporal",
            "fx_shockwave": "spatial",
            "col_duotone": "color",
            "fx_particle_burst": "skill_emphasis",
            "fx_silhouette_glow": "character_follow",
            "fx_anamorphic_streak": "lens",
            "fx_zoom_blur_center": "spatial",
            "col_split_tone": "color",
        }
        conflicts = (("fx_halation", "fx_rgb_split"),)
        descriptions = {"shake_translate_x": "横方向の小刻みな揺れ"}
        candidates = vc.build_reselect_candidates(
            ["col_teal_orange"], systems, conflicts,
            descriptions=descriptions)
        ids = [c["id"] for c in candidates]
        self.assertGreaterEqual(len(candidates), 8)
        self.assertLessEqual(len(candidates), 12)
        self.assertNotIn("col_duotone", ids)     # same system
        self.assertNotIn("col_split_tone", ids)  # same system
        self.assertIn("shake_translate_x", ids)
        by_id = {c["id"]: c for c in candidates}
        self.assertEqual(
            by_id["shake_translate_x"]["description"],
            "横方向の小刻みな揺れ")
        # missing description -> system fallback, still 1 line
        self.assertIn("系統の技法",
                      by_id["fx_afterimage"]["description"])
        # conflict pair never both offered
        self.assertFalse(
            "fx_halation" in ids and "fx_rgb_split" in ids)


class TriggerAndTemperatureTest(unittest.TestCase):
    def test_vividness_3_forced_attempt_logged(self):
        _shot_out, diag, _ev, ask, logs = _apply(
            {"techniques": ["fx_speed_lines"], "reason": "x"})
        self.assertEqual(diag["reselect_attempted"], 1)
        self.assertTrue(any(
            "vividness=3<=3: forced reselect attempt" in m
            for m in logs))

    def test_vividness_above_3_no_attempt(self):
        _shot_out, diag, _ev, ask, logs = _apply(
            {"techniques": ["fx_speed_lines"], "reason": "x"},
            evaluation=dict(EVAL, vividness=4))
        ask.assert_not_called()
        self.assertEqual(diag["reselect_attempted"], 0)
        self.assertFalse(any("forced reselect" in m for m in logs))

    def _capture_payload(self, **kwargs):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(json.loads(req.data))

            class R:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def read(self):
                    return (b'{"message":{"content":'
                            b'"{\\"techniques\\":[\\"fx_speed_lines\\"],'
                            b'\\"reason\\":\\"ok\\"}"}}')
            return R()

        with tempfile.NamedTemporaryFile(
                suffix=".jpg", delete=False) as f:
            f.write(b"x")
            path = f.name
        with mock.patch.object(
                vc.urllib.request, "urlopen", fake_urlopen):
            vc._ask_vlm("p", [path], "qwen3-vl:4b", "http://x", 5,
                        progress=lambda _m: None, **kwargs)
        return calls[0]

    def test_reselect_temperature_hotter_evaluation_unchanged(self):
        payload = self._capture_payload(
            schema=vc._RESELECT_SCHEMA, num_ctx=8192,
            temperature=vc.RESELECT_TEMPERATURE)
        self.assertEqual(payload["options"]["temperature"], 0.6)
        self.assertEqual(payload["format"], vc._RESELECT_SCHEMA)
        default = self._capture_payload()
        self.assertEqual(default["options"]["temperature"], 0.2)


if __name__ == "__main__":
    unittest.main()
