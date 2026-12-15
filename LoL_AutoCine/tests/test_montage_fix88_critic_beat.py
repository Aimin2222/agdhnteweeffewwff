"""fix88: VLM映像評価ループ + janetto few-shot + 音ハメ判断。

DeepSeek案を適応: LoRA学習・文字・グレイン・緩い上限
(shake2.0/punch0.30)は不採用。既存ornith-1.5:9b vision +
few-shot基準 + 既存cap内のboostのみ。
"""
import json
import unittest
from unittest import mock

from montage_studio import production, video_critic
from montage_studio.optional_tools import (
    JANETTO_FEWSHOT, choose_presentation_ollama,
    presentation_schema, validate_presentation_choice)
from montage_studio.presentation import (
    build_presentation, validate_presentation)

SHOT = {"shot_id": "shot-001", "output_start": 600,
        "output_end": 600 + 360, "anchor_output": 600 + 240,
        "events": [{"role": "kill", "output_frame": 600 + 240}]}
ROW = {"tier": "hot", "energy": 0.8, "index": 0, "bpm": 120.0}
BEATS = [15 + 30 * i for i in range(40)]


def _style(tier="hot"):
    pres = build_presentation(
        dict(SHOT), dict(ROW, tier=tier), beat_frames=BEATS)
    return {"presentation": pres}


class Fix88CriticBeatTest(unittest.TestCase):
    def test_beat_accent_schema_and_old_shape(self):
        schema = presentation_schema(["shot-001"])
        props = schema["properties"]["shots"]["items"]["properties"]
        self.assertEqual(props["beat_accent"]["maximum"], 1.0)
        row = {"shot_id": "shot-001", "tier": "hot", "lut": "sun",
               "transition": "dissolve", "transition_seconds": 0.12,
               "punch": 0.10, "slow_min_speed": 0.45,
               "camera_preset": "push_in", "bloom_opacity": 0.28,
               "shake": 1.4, "flash_brightness": 0.60,
               "beat_accent": 0.95}
        out = validate_presentation_choice(
            {"shots": [row]}, ["shot-001"])
        self.assertEqual(out[0]["beat_accent"], 0.95)
        self.assertIsNone(validate_presentation_choice(
            {"shots": [dict(row, beat_accent=2.0)]}, ["shot-001"]))
        old = {k: v for k, v in row.items() if k != "beat_accent"}
        out = validate_presentation_choice(
            {"shots": [old]}, ["shot-001"])
        self.assertIsNone(out[0]["beat_accent"])

    def test_prompt_has_fewshot_and_beat_offsets(self):
        captured = {}

        def fake_request(method, path, body=None, timeout=5):
            if path == "/api/tags":
                return {"models": [{"name": "qwen3:4b"}]}
            captured["prompt"] = body["prompt"]
            row = {"shot_id": "shot-001", "tier": "hot",
                   "lut": "sun", "transition": "dissolve",
                   "transition_seconds": 0.12, "punch": 0.10,
                   "slow_min_speed": 0.45,
                   "camera_preset": "push_in",
                   "bloom_opacity": 0.28, "shake": 1.4,
                   "flash_brightness": 0.60, "beat_accent": 1.0}
            return {"done": True, "model": "qwen3:4b",
                    "response": json.dumps({"shots": [row]})}

        plan = {"shots": [dict(SHOT)], "beat_frames": BEATS,
                "downbeat_frames": [840]}
        judgment = {"shots": [{"shot_id": "shot-001",
                               "tier": "hot", "energy": 0.8,
                               "bpm": 120.0, "kill_count": 1,
                               "position": "finale",
                               "is_final": True}]}
        choice, report = choose_presentation_ollama(
            plan, judgment,
            {"ollama_presentation": True,
             "ollama_model": "qwen3:4b"},
            request=fake_request)
        self.assertEqual(report["status"], "USED")
        self.assertEqual(choice[0]["beat_accent"], 1.0)
        prompt = captured["prompt"]
        self.assertIn("Examples (follow this pattern)", prompt)
        self.assertIn("beat_accent", prompt)
        self.assertIn('"downbeat_offset_seconds": 0.0', prompt)
        self.assertIn("Weak pattern to avoid", JANETTO_FEWSHOT)

    def test_beat_accent_scales_within_caps(self):
        plain = build_presentation(dict(SHOT), dict(ROW),
                                   beat_frames=BEATS)
        on = build_presentation(dict(SHOT), dict(ROW),
                                beat_frames=BEATS,
                                ai_beat_accent=1.0)
        off = build_presentation(dict(SHOT), dict(ROW),
                                 beat_frames=BEATS,
                                 ai_beat_accent=0.0)
        self.assertGreater(on["impact"]["brightness_boost"],
                           plain["impact"]["brightness_boost"])
        self.assertLess(off["impact"]["brightness_boost"],
                        plain["impact"]["brightness_boost"])
        self.assertLessEqual(on["impact"]["brightness_boost"], 0.10)
        self.assertLessEqual(on["impact"]["saturation_boost"], 0.6)
        self.assertEqual(on["beat_accent"], 1.0)
        validate_presentation(on)

    def test_critic_validation_and_boost_caps(self):
        self.assertIsNone(video_critic.validate_evaluation(
            {"vividness": 9, "color_harmony": 3,
             "motion_energy": 3, "adjustments": []}))
        self.assertIsNone(video_critic.validate_evaluation(
            {"vividness": 2, "color_harmony": 3,
             "motion_energy": 3,
             "adjustments": ["add_text"]}))
        styles = {"shot-001": _style(), "shot-002": _style("quiet")}
        rows = {"shot-001": {"tier": "hot"},
                "shot-002": {"tier": "quiet"}}
        weak = {"vividness": 2, "color_harmony": 3,
                "motion_energy": 2,
                "adjustments": list(video_critic.ADJUSTMENTS),
                "reason": "弱い"}
        new, changed, notes = video_critic.apply_feedback(
            styles, {"shot-001": weak, "shot-002": weak}, rows)
        self.assertEqual(changed, ["shot-001"])  # quiet untouched
        pres = new["shot-001"]["presentation"]
        self.assertLessEqual(pres["glow"]["kill_boost"], 0.25)
        self.assertLessEqual(pres["shake"]["scale"], 1.5)
        self.assertLessEqual(pres["impact"]["zoom"], 0.11)
        validate_presentation(pres)
        # Original styles not mutated.
        self.assertNotEqual(
            styles["shot-001"]["presentation"]["glow"]["kill_boost"],
            pres["glow"]["kill_boost"])
        # Strong shot: no change even with adjustments named.
        strong = dict(weak, vividness=5, color_harmony=5,
                      motion_energy=5)
        _new, changed, _notes = video_critic.apply_feedback(
            styles, {"shot-001": strong}, rows)
        self.assertEqual(changed, [])

    def test_critic_round_fake_vlm_and_failure(self):
        plan = {"shots": [dict(SHOT)],
                "auto_judgment": {"shots": [
                    {"shot_id": "shot-001", "tier": "hot",
                     "energy": 0.8, "is_final": True}]}}
        styles = {"shot-001": _style()}

        def fake_request(method, path, body=None, timeout=5):
            if path == "/api/tags":
                return {"models": [{"name": "ornith-1.5:9b"}]}
            self.assertTrue(body["messages"][0]["images"])
            self.assertIn("Janetto-style criteria",
                          body["messages"][0]["content"])
            return {"message": {"content": json.dumps({
                "vividness": 2, "color_harmony": 3,
                "motion_energy": 2,
                "adjustments": ["boost_bloom", "stronger_flash"],
                "reason": "地味"})}}

        with mock.patch.object(
                video_critic, "extract_frames",
                return_value=[("kill", __file__)]), \
                mock.patch.object(
                    video_critic.Path, "is_file",
                    return_value=True):
            new, report = video_critic.critic_round(
                plan, styles, "candidate.mp4", "ffmpeg",
                request=fake_request)
        self.assertEqual(report["status"], "USED")
        self.assertEqual(report["changed_shots"], ["shot-001"])
        self.assertGreater(
            new["shot-001"]["presentation"]["glow"]["kill_boost"],
            styles["shot-001"]["presentation"]["glow"]["kill_boost"])

        def dead_request(method, path, body=None, timeout=5):
            raise ConnectionError("down")

        with mock.patch.object(
                video_critic.Path, "is_file", return_value=True):
            same, report = video_critic.critic_round(
                plan, styles, "candidate.mp4", "ffmpeg",
                request=dead_request)
        self.assertIs(same, styles)
        self.assertEqual(report["status"], "UNAVAILABLE")

    def test_wrapper_rerenders_only_when_boosted(self):
        calls = []

        def fake_once(root, project, plan, styles, captures,
                      assets, engine, ffmpeg, ffprobe, start,
                      stop, progress, **kw):
            calls.append(dict(styles))
            return [], "candidate.mp4", {}

        boosted = {"shot-001": _style()}
        with mock.patch.object(
                production, "_render_bundle_once", fake_once), \
                mock.patch(
                    "montage_studio.video_critic.critic_round",
                    return_value=(boosted, {
                        "status": "USED",
                        "changed_shots": ["shot-001"]})) as critic:
            styles = {"shot-001": _style()}
            _rows, _cand, qa = production._render_bundle(
                "root", {"_video_critic": True}, {"shots": []},
                styles, {}, {}, {}, "ffmpeg", "ffprobe", 0,
                None, lambda s: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(qa["video_critic"]["status"], "USED")
        self.assertIs(styles["shot-001"], boosted["shot-001"])
        # Gate off: single render, critic never called.
        calls.clear()
        with mock.patch.object(
                production, "_render_bundle_once", fake_once), \
                mock.patch(
                    "montage_studio.video_critic.critic_round") as critic:
            production._render_bundle(
                "root", {}, {"shots": []}, {"shot-001": _style()},
                {}, {}, {}, "ffmpeg", "ffprobe", 0, None,
                lambda s: None)
        self.assertEqual(len(calls), 1)
        critic.assert_not_called()


if __name__ == "__main__":
    unittest.main()
