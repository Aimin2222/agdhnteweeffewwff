# -*- coding: utf-8 -*-
"""追加指示1-5の検証テスト（合成データのみ）。

対象:
- 2段階AI (qwen3:4b -> qwen3-vl:4b) の直列ゲート/keep_alive
- 却下済み演出（文字/グレイン/定数CA/between点滅）の再混入防止
- 低スコアのみブーストするVLM批評
- replayonly / multiangle の映像ソース分離
- pre-kill 4秒 / xfade 0.15秒 / スピードランプ下限
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from montage_studio import ai_director
from montage_studio import janetto_style
from montage_studio import model_gate
from montage_studio import one_click
from montage_studio import video_critic


def _shot(sid="s1", **kw):
    base = {
        "shot_id": sid,
        "start": 8.0,
        "end": 12.0,
        "anchor_time": 10.0,
        "output_start": 0.0,
        "output_end": 4.0,
        "kill_time": 10.0,
        "events": [],
        "skillshot": False,
        "multi_kill": False,
        "multi_kill_count": 1,
        "is_finale": False,
        "ai_tier": "medium",
        "speed_ramp": {
            "segments": [
                {"start": 0.0, "end": 1.5, "speed": 1.2},
                {"start": 1.5, "end": 2.5, "speed": 0.6},
                {"start": 2.5, "end": 4.0, "speed": 1.0},
            ]
        },
    }
    base.update(kw)
    return base


class ModelGateTest(unittest.TestCase):
    def test_shared_lock_and_unload_value(self):
        self.assertIs(ai_director.MODEL_LOCK, video_critic.MODEL_LOCK)
        self.assertIs(ai_director.MODEL_LOCK, model_gate.MODEL_LOCK)
        self.assertEqual(model_gate.keep_alive_unload(), 0)

    def test_director_payload_unloads_and_disables_think(self):
        payload = ai_director._ollama_payload("p", "qwen3:4b")
        self.assertEqual(payload["keep_alive"], 0)
        self.assertIs(payload["think"], False)
        self.assertEqual(payload["format"], "json")
        self.assertIs(payload["stream"], False)
        other = ai_director._ollama_payload("p", "other:1b")
        self.assertEqual(other["keep_alive"], 0)
        self.assertNotIn("think", other)

    def test_vlm_payload_unloads_and_disables_think(self):
        payload = video_critic._vlm_payload("p", ["a.png"], "qwen3-vl:4b")
        self.assertEqual(payload["keep_alive"], 0)
        self.assertIs(payload["think"], False)
        self.assertEqual(payload["model"], "qwen3-vl:4b")
        self.assertEqual(payload["messages"][0]["images"], ["a.png"])
        self.assertTrue(payload["messages"][0]["content"]
                        .startswith("/no_think"))
        self.assertGreaterEqual(payload["options"]["num_ctx"], 16384)
        self.assertGreaterEqual(payload["options"]["num_predict"], 2000)

    def test_json_is_recovered_from_thinking(self):
        text = ('thinking... {"vividness": 2, "reason": "x"} '
                'more {"vividness": 3, "reason": "y"}')
        out = video_critic._json_from_text(text)
        self.assertEqual(out["vividness"], 3)
        self.assertIsNone(video_critic._json_from_text("no json"))


class AiDirectorTest(unittest.TestCase):
    def test_banned_effects_are_ignored(self):
        plan = {"shots": [_shot()]}
        ai = {"shots": [{
            "shot_id": "s1",
            "text": "KILL",
            "rgbashift": 6,
            "vignette": "PI/5",
            "grain": 4,
            "bloom_opacity": 0.90,
            "shake": 9.0,
            "flash_brightness": 0.90,
            "speed_ramp_slow": 0.10,
            "skillshot_color": "violet",
            "reason": "test",
        }]}
        out = ai_director._validate_and_apply(plan, ai)
        shot = out["shots"][0]
        for key in ("ai_text", "ai_rgbashift", "ai_vignette", "ai_grain"):
            self.assertNotIn(key, shot)
        self.assertLessEqual(shot["ai_bloom_opacity"], 0.40)
        self.assertLessEqual(shot["ai_shake"], 1.5)
        self.assertLessEqual(shot["ai_flash_brightness"], 0.55)
        self.assertGreaterEqual(
            shot["speed_ramp"]["segments"][1]["speed"], 0.50)
        self.assertEqual(shot["ai_skillshot_color"], "violet")
        self.assertTrue(out["ai_director"]["banned_fields_ignored"])

    def test_model_failure_keeps_rule_plan(self):
        plan = {"shots": [_shot()]}
        with mock.patch.object(ai_director, "_cache_get",
                               return_value=None), \
                mock.patch.object(ai_director, "_ask_ollama",
                                  side_effect=RuntimeError("no model")):
            out = ai_director.apply_ai_director(
                plan, {"ai_director": True}, progress=lambda _m: None)
        self.assertEqual(len(out["shots"]), 1)
        self.assertFalse(out["ai_director"]["enabled"])
        self.assertIn("no model", out["ai_director"]["error"])


class CriticTest(unittest.TestCase):
    def test_normalise_low_and_high_scores(self):
        low = video_critic._normalise_evaluation({
            "vividness": 2, "color_harmony": 3, "motion_energy": 4,
            "adjustments": ["boost_bloom", "bogus"],
        })
        self.assertTrue(low["low_score"])
        self.assertEqual(low["score_average"], 3.0)
        self.assertEqual(low["adjustments"], ["boost_bloom"])
        high = video_critic._normalise_evaluation({
            "vividness": 5, "color_harmony": 4, "motion_energy": 4,
            "adjustments": ["stronger_shake"],
        })
        self.assertFalse(high["low_score"])

    def test_only_low_scores_are_boosted(self):
        plan = {"shots": [_shot("low"), _shot("high")]}
        evaluations = {
            "low": {"vividness": 2, "color_harmony": 2,
                    "motion_energy": 2, "adjustments": []},
            "high": {"vividness": 5, "color_harmony": 5,
                     "motion_energy": 5,
                     "adjustments": ["stronger_shake"]},
        }
        out, changed = video_critic.apply_critic_feedback(
            plan, evaluations, {}, progress=lambda _m: None)
        low, high = out["shots"]
        self.assertEqual(changed, 1)
        self.assertTrue(low.get("critic_boosted"))
        self.assertGreater(low.get("ai_bloom_opacity", 0), 0.26)
        self.assertFalse(high.get("critic_boosted"))
        self.assertEqual(evaluations["high"]["decision"], "score_ok")

    def test_boost_respects_caps(self):
        plan = {"shots": [_shot("cap", ai_saturation=1.79)]}
        evaluations = {"cap": {
            "vividness": 2, "color_harmony": 2, "motion_energy": 4,
            "adjustments": ["more_saturation"]}}
        out, changed = video_critic.apply_critic_feedback(
            plan, evaluations, {}, progress=lambda _m: None)
        self.assertEqual(changed, 1)
        self.assertLessEqual(
            out["shots"][0]["ai_saturation"], video_critic.CAP_SATURATION)

    def test_critic_round_reports_per_shot_diagnostics(self):
        plan = {"shots": [_shot("low"), _shot("high")]}
        evals = {
            "low": video_critic._normalise_evaluation({
                "vividness": 2, "color_harmony": 2,
                "motion_energy": 2, "adjustments": []}),
            "high": video_critic._normalise_evaluation({
                "vividness": 5, "color_harmony": 5,
                "motion_energy": 5, "adjustments": []}),
        }
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(video_critic, "extract_shot_frames",
                                  return_value=[("start", "f.png")]), \
                mock.patch.object(video_critic, "evaluate_shot",
                                  side_effect=lambda shot, *_a, **_k:
                                  evals.get(shot["shot_id"])):
            out, changed = video_critic.critic_round(
                plan, "video.mp4", one_click._sanitize_cfg({}), tmp,
                progress=lambda _m: None)
        diag = out["critic"]
        self.assertEqual(diag["evaluated"], 2)
        self.assertEqual(diag["changed"], 1)
        self.assertTrue(diag["rerender"])
        self.assertEqual(diag["boosted_shots"], ["low"])
        self.assertIn("low", diag["evaluations"])


class JanettoStyleTest(unittest.TestCase):
    def test_prompt_has_no_banned_output_fields(self):
        prompt = janetto_style.build_critic_prompt(
            _shot(), ["start", "kill", "end"], n_refs=2)
        for banned in ('"text"', '"rgbashift"', '"vignette"',
                       '"grain"'):
            self.assertNotIn(banned, prompt)
        self.assertIn('"adjustments"', prompt)
        self.assertIn("boost_bloom", prompt)
        self.assertIn("2.5", prompt)
        self.assertIn("REF_0", prompt)
        self.assertNotIn('"missing_vs_ref"', prompt)
        self.assertTrue(prompt.lstrip().startswith("/no_think"))
        compact = janetto_style.build_critic_prompt(
            _shot(), ["start", "kill"], compact=True)
        self.assertIn('"vividness"', compact)
        self.assertNotIn("missing_vs_ref", compact)


class DefaultsTest(unittest.TestCase):
    def test_aimin_defaults_and_floors(self):
        cfg = one_click._sanitize_cfg({
            "pre_kill_seconds": 1.0,
            "film_grain": 9,
        })
        self.assertGreaterEqual(cfg["pre_kill_seconds"], 4.0)
        self.assertEqual(cfg["film_grain"], 0)
        self.assertEqual(cfg["vlm_model"], "qwen3-vl:4b")
        self.assertEqual(one_click.XFADE_DURATION, 0.15)
        self.assertIsNone(cfg["vignette"])

    def test_beat_params_are_smooth(self):
        bp = one_click._beat_params([0.0, 0.5, 1.0, 1.5])
        self.assertNotIn("ca_expr", bp)
        for key in ("brightness_expr", "zoom_breath_expr"):
            expr = bp[key]
            self.assertNotIn("if(", expr)
            self.assertNotIn("between(", expr)

    def test_speed_ramp_never_below_half(self):
        for skill in (False, True):
            ramp = one_click._speed_ramp(
                4.0, 2.0, True, energy_curve=[1.0] * 20,
                skillshot=skill)
            for seg in ramp["segments"]:
                self.assertGreaterEqual(seg["speed"], 0.50)


class RenderEffectTest(unittest.TestCase):
    def _vf(self, shot):
        captured = {}

        def fake_run(cmd, *_a, **_k):
            captured["cmd"] = cmd

        with mock.patch.object(one_click, "_run", fake_run), \
                mock.patch.object(
                    one_click, "_prepare_shot_timing",
                    return_value=(0.0, 2.0, 0.8, 0.0, 2.0)):
            one_click._render_shot_base(
                shot, "dummy.mp4", one_click._sanitize_cfg({}),
                "out.mp4", 60, 60.0, False)
        cmd = captured["cmd"]
        return cmd[cmd.index("-vf") + 1]

    def test_rejected_effects_are_not_generated(self):
        vf = self._vf(_shot(skillshot=True, source_kind="3d"))
        self.assertNotIn("drawtext", vf)
        self.assertNotIn("SKILLSHOT", vf)
        self.assertNotIn("noise=", vf)
        self.assertNotIn("between(", vf)
        self.assertNotIn("rgbashift=rh=2:bh=-2", vf)
        self.assertNotIn("enable='not(", vf)
        self.assertIn("zoompan", vf)
        self.assertIn("exp(-pow", vf)
        self.assertIn("gblur", vf)
        self.assertIn("saturation=", vf)

    def test_recording_source_is_not_zoomed(self):
        vf = self._vf(_shot(source_kind="recording"))
        self.assertNotIn("zoompan", vf)
        self.assertIn("scale=", vf)
        self.assertIn("pad=", vf)


class SourceAssignmentTest(unittest.TestCase):
    def test_replayonly_never_uses_recording(self):
        plan = {"shots": [_shot("a"), _shot("b", skillshot=True)],
                "sources": {"recording": "recording.mp4",
                            "replay": "replay.mp4"}}
        cfg = one_click._sanitize_cfg({"replayonly_mode": True})
        out, diag = one_click.assign_render_sources(
            plan, "recording.mp4", cfg,
            progress=lambda _m: None)
        self.assertEqual(diag["mode"], "replayonly")
        self.assertFalse(diag["recording_used"])
        self.assertTrue(diag["replay_used"])
        for shot in out["shots"]:
            self.assertEqual(shot["source_kind"], "3d")
            self.assertEqual(shot["render_source"], "replay.mp4")

    def test_replayonly_rejects_recording_only(self):
        plan = {"shots": [_shot()],
                "sources": {"recording": "recording.mp4",
                            "replay": None}}
        cfg = one_click._sanitize_cfg({"replayonly_mode": True})
        with self.assertRaises(ValueError):
            one_click.assign_render_sources(
                plan, "recording.mp4", cfg,
                progress=lambda _m: None)

    def test_multiangle_contrasts_recording_and_replay(self):
        plan = {"shots": [
            _shot("open"),
            _shot("kill", multi_kill=True, multi_kill_count=2),
        ], "sources": {"recording": "recording.mp4",
                       "replay": "replay.mp4"}}
        cfg = one_click._sanitize_cfg({"replayonly_mode": False})
        out, diag = one_click.assign_render_sources(
            plan, "recording.mp4", cfg,
            progress=lambda _m: None)
        self.assertEqual(diag["shot_sources"], ["recording", "3d"])
        self.assertTrue(diag["recording_original_size"])
        self.assertTrue(diag["replay_resized"])
        self.assertEqual(out["shots"][0]["render_source"],
                         "recording.mp4")
        self.assertEqual(out["shots"][1]["render_source"],
                         "replay.mp4")


class XfadeTest(unittest.TestCase):
    def test_xfade_duration_is_capped(self):
        captured = {}

        def fake_run(cmd, *_a, **_k):
            captured["cmd"] = cmd

        with mock.patch.object(one_click, "_run", fake_run), \
                mock.patch.object(
                    one_click, "_probe_video_info",
                    return_value={"width": 1920, "height": 1080,
                                  "fps": 60}):
            one_click._xfade_chain(
                [("a.mp4", 3.0), ("b.mp4", 3.0)], "out.mp4", 1.0,
                has_audio=False)
        cmd = captured["cmd"]
        fc = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("xfade=transition=fade:duration=0.150", fc)
        self.assertNotIn("duration=1.000", fc)


if __name__ == "__main__":
    unittest.main()
