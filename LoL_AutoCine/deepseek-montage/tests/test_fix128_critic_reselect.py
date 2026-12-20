# -*- coding: utf-8 -*-
"""fix128 Workstream B: critic AI technique reselect.

vividness <= 3 (even when the average score is > 3 and the
existing boost does not fire) -> the critic AI itself picks
additional technique id(s) from a different system than the
shot's current ai_techniques.  The program only validates:
invalid / same-system / conflicting / empty answers and any VLM
failure keep the original shot unchanged (completion-first, no
program-chosen fallback ids).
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


def _run_round(plan, evaluation, ask_side_effect=None,
               ask_return=None):
    """critic_round with mocked frames/evaluate/_ask_vlm/unload."""
    logs = []
    with tempfile.TemporaryDirectory() as tmp:
        frame = Path(tmp) / "kill.jpg"
        frame.write_bytes(b"\xff\xd8" + b"x" * 400)
        ask_kwargs = {}
        if ask_side_effect is not None:
            ask_kwargs["side_effect"] = ask_side_effect
        else:
            ask_kwargs["return_value"] = ask_return
        with mock.patch.object(
                vc, "extract_shot_frames",
                return_value=[("kill", str(frame))]), \
             mock.patch.object(
                vc, "evaluate_shot",
                return_value=dict(evaluation)), \
             mock.patch.object(
                vc, "_ask_vlm", **ask_kwargs) as ask, \
             mock.patch.object(vc, "_unload_vlm") as unload:
            out, changed = vc.critic_round(
                plan, "video.mp4", dict(CFG), tmp,
                progress=logs.append)
    return out, changed, ask, unload, logs


class ReselectRoundTest(unittest.TestCase):
    def test_valid_different_system_applied_avg_above_3(self):
        # vividness 2 but average 4.0: existing boost must NOT
        # fire, reselect must.
        plan = {"shots": [_shot()]}
        out, changed, ask, unload, _logs = _run_round(
            plan,
            {"vividness": 2, "color_harmony": 5,
             "motion_energy": 5, "adjustments": [],
             "reason": "地味"},
            ask_return={"techniques": ["fx_mosaic_character",
                                       "fx_speed_lines"],
                        "reason": "キャラ強調で派手に"})
        shot = out["shots"][0]
        self.assertEqual(changed, 1)
        # director choices kept, AI ids appended (masking +
        # skill_emphasis: both differ from color/camera)
        self.assertEqual(
            shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep",
             "fx_mosaic_character", "fx_speed_lines"])
        self.assertTrue(shot["critic_boosted"])
        self.assertTrue(shot["critic_reselected"])
        self.assertEqual(
            shot["critic_reselect"]["added"],
            ["fx_mosaic_character", "fx_speed_lines"])
        self.assertEqual(
            shot["critic_reselect"]["systems"],
            ["masking", "skill_emphasis"])
        # no numeric boost happened (average was fine)
        self.assertEqual(shot["ai_contrast"], 1.0)
        self.assertEqual(shot["ai_saturation"], 1.1)
        diag = out["critic"]
        self.assertEqual(diag["evaluated"], 1)
        self.assertEqual(diag["changed"], 1)
        self.assertTrue(diag["rerender"])
        self.assertEqual(diag["reselect_attempted"], 1)
        self.assertEqual(diag["reselect_succeeded"], 1)
        self.assertEqual(diag["reselect_failed"], 0)
        self.assertEqual(diag["reselected_shots"], ["shot-001"])
        self.assertTrue(
            diag["evaluations"]["shot-001"]["reselect"]
            ["succeeded"])
        # second VLM call inside the round, resident keep_alive,
        # reselect schema; wrapper still unloads afterwards
        ask.assert_called_once()
        _args, kwargs = ask.call_args
        self.assertEqual(kwargs["keep_alive"], "180s")
        self.assertIn("techniques",
                      kwargs["schema"]["properties"])
        prompt = _args[0]
        self.assertIn("col_teal_orange(color)", prompt)
        self.assertIn("禁止", prompt)          # current systems
        self.assertIn("masking", prompt)       # grouped catalog
        self.assertIn("fx_mosaic_character", prompt)
        self.assertIn("キャラクターROI", prompt)
        self.assertIn("上限はありません", prompt)
        self.assertIn("同時使用不可", prompt)  # conflicts
        unload.assert_called_once()

    def test_same_system_rejected_original_kept(self):
        plan = {"shots": [_shot()]}
        before = copy.deepcopy(plan["shots"][0])
        out, changed, _ask, _unload, _logs = _run_round(
            plan,
            {"vividness": 3, "color_harmony": 5,
             "motion_energy": 5, "adjustments": [],
             "reason": "地味"},
            # col_noir is color = a current system
            ask_return={"techniques": ["col_noir"],
                        "reason": "色を変える"})
        shot = out["shots"][0]
        self.assertEqual(changed, 0)
        self.assertEqual(shot["ai_techniques"],
                         before["ai_techniques"])
        self.assertNotIn("critic_reselected", shot)
        self.assertNotIn("critic_boosted", shot)
        diag = out["critic"]
        self.assertEqual(diag["evaluated"], 1)
        self.assertEqual(diag["reselect_attempted"], 1)
        self.assertEqual(diag["reselect_succeeded"], 0)
        self.assertEqual(diag["reselect_failed"], 1)
        self.assertFalse(diag["rerender"])
        self.assertIn(
            "same_system",
            diag["evaluations"]["shot-001"]["reselect"]["error"])

    def test_boost_and_reselect_coexist_counted_once(self):
        plan = {"shots": [_shot()]}
        out, changed, _ask, _unload, _logs = _run_round(
            plan,
            {"vividness": 2, "color_harmony": 2,
             "motion_energy": 2,
             "adjustments": ["increase_contrast"],
             "reason": "全体に地味"},
            ask_return={"techniques": ["spd_slow_kill"],
                        "reason": "キルをスローで強調"})
        shot = out["shots"][0]
        self.assertEqual(changed, 1)  # one shot, counted once
        self.assertGreater(shot["ai_contrast"], 1.0)  # boost
        self.assertEqual(shot["ai_techniques"][-1],
                         "spd_slow_kill")             # reselect
        diag = out["critic"]
        self.assertEqual(diag["boost_changed"], 1)
        self.assertEqual(diag["reselect_succeeded"], 1)

    def test_vividness_above_3_never_triggers(self):
        plan = {"shots": [_shot()]}
        out, changed, ask, _unload, _logs = _run_round(
            plan,
            {"vividness": 4, "color_harmony": 4,
             "motion_energy": 4, "adjustments": [],
             "reason": "良い"},
            ask_return={"techniques": ["fx_speed_lines"],
                        "reason": "x"})
        ask.assert_not_called()
        self.assertEqual(changed, 0)
        self.assertEqual(out["critic"]["reselect_attempted"], 0)
        self.assertEqual(
            out["shots"][0]["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep"])

    def test_vlm_failure_keeps_original_and_completes(self):
        for exc in (TimeoutError("timed out"),
                    RuntimeError("VLM failed all variants")):
            with self.subTest(exc=type(exc).__name__):
                plan = {"shots": [_shot()]}
                out, changed, _ask, unload, _logs = _run_round(
                    plan,
                    {"vividness": 1, "color_harmony": 5,
                     "motion_energy": 5, "adjustments": [],
                     "reason": "地味"},
                    ask_side_effect=exc)
                shot = out["shots"][0]
                self.assertEqual(changed, 0)
                self.assertEqual(
                    shot["ai_techniques"],
                    ["col_teal_orange", "cam_orbit_sweep"])
                self.assertNotIn("critic_reselected", shot)
                diag = out["critic"]
                # evaluated gate untouched: still evaluated=1,
                # round completed (no discard / no exception)
                self.assertEqual(diag["evaluated"], 1)
                self.assertEqual(diag["status"], "USED")
                self.assertEqual(diag["reselect_failed"], 1)
                unload.assert_called_once()


class ReselectValidationTest(unittest.TestCase):
    def _apply(self, answer, shot=None):
        shot = shot or _shot()
        plan = {"shots": [shot]}
        evaluations = {"shot-001": {
            "vividness": 2, "color_harmony": 5,
            "motion_energy": 5, "reason": "地味"}}
        with mock.patch.object(vc, "_ask_vlm",
                               return_value=answer) as ask:
            out, diag = vc.apply_critic_reselect(
                plan, evaluations, dict(CFG),
                progress=lambda _m: None)
        return out["shots"][0], diag, evaluations, ask

    def test_invalid_answers_keep_original_no_program_ids(self):
        cases = {
            "empty": {"techniques": [], "reason": "なし"},
            "unknown": {"techniques": ["fx_does_not_exist"],
                        "reason": "x"},
            "duplicate_current": {
                "techniques": ["col_teal_orange"], "reason": "x"},
            "duplicate_added": {
                "techniques": ["fx_speed_lines",
                               "fx_speed_lines"], "reason": "x"},
            "conflict_added": {
                # masking pair that cancels out
                "techniques": ["fx_mosaic_character",
                               "fx_pixel_dissolve"],
                "reason": "x"},
            "too_many": {
                "techniques": ["fx_speed_lines", "spd_slow_kill",
                               "fx_mosaic_character",
                               "aud_beat_pulse"],
                "reason": "x"},
            "missing_key": {"reason": "x"},
            "non_dict": ["fx_speed_lines"],
        }
        for name, answer in cases.items():
            with self.subTest(case=name):
                shot, diag, evaluations, _ask = self._apply(answer)
                # unchanged: program never substitutes its own ids
                self.assertEqual(
                    shot["ai_techniques"],
                    ["col_teal_orange", "cam_orbit_sweep"])
                self.assertNotIn("critic_reselected", shot)
                self.assertEqual(diag["reselect_succeeded"], 0)
                self.assertEqual(diag["reselect_failed"], 1)
                self.assertTrue(
                    evaluations["shot-001"]["reselect"]["error"])

    def test_already_reselected_not_reselected_again(self):
        shot = _shot(critic_reselected=True)
        out_shot, diag, evaluations, ask = self._apply(
            {"techniques": ["fx_speed_lines"], "reason": "x"},
            shot=shot)
        ask.assert_not_called()
        self.assertEqual(diag["reselect_attempted"], 0)
        self.assertEqual(
            evaluations["shot-001"]["reselect"]["error"],
            "already_reselected")
        self.assertEqual(
            out_shot["ai_techniques"],
            ["col_teal_orange", "cam_orbit_sweep"])

    def test_timeout_skips_remaining_reselects(self):
        plan = {"shots": [_shot("shot-001"), _shot("shot-002")]}
        evaluations = {
            sid: {"vividness": 2, "color_harmony": 5,
                  "motion_energy": 5, "reason": "地味"}
            for sid in ("shot-001", "shot-002")}
        with mock.patch.object(
                vc, "_ask_vlm",
                side_effect=TimeoutError("timed out")) as ask:
            _out, diag = vc.apply_critic_reselect(
                plan, evaluations, dict(CFG),
                progress=lambda _m: None)
        ask.assert_called_once()  # second shot not attempted
        self.assertEqual(diag["reselect_attempted"], 1)
        self.assertEqual(diag["reselect_failed"], 1)
        self.assertEqual(
            evaluations["shot-002"]["reselect"]["error"],
            "skipped_after_timeout")
        for shot in plan["shots"]:
            self.assertEqual(
                shot["ai_techniques"],
                ["col_teal_orange", "cam_orbit_sweep"])


class AskVlmSchemaTest(unittest.TestCase):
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
                            b'"{\\"techniques\\":[],'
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

    def test_custom_schema_and_ctx(self):
        payload = self._capture_payload(
            schema=vc._RESELECT_SCHEMA, num_ctx=8192)
        self.assertEqual(payload["format"], vc._RESELECT_SCHEMA)
        self.assertEqual(payload["options"]["num_ctx"], 8192)

    def test_default_schema_unchanged(self):
        payload = self._capture_payload()
        self.assertIn("vividness",
                      payload["format"]["properties"])
        self.assertEqual(payload["options"]["num_ctx"], 4096)
        self.assertEqual(payload["options"]["num_predict"], 600)


if __name__ == "__main__":
    unittest.main()
