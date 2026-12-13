"""fix27: optional editing tools (Beat This! / ASS / xfade /
PySceneDetect / Ollama presentation), synthetic data only.

Every tool must degrade to the previous behaviour when the package
or service is absent or its output is invalid; production never
stops because an optional tool is missing.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media, optional_tools, production_render
from montage_studio.auto_judgment import build_auto_judgment, styles_for_plan
from montage_studio.optional_tools import (
    analyze_beat_this, choose_presentation_ollama, measure_scene_motion,
    optional_config, optional_report, validate_beat_result,
    validate_presentation_choice,
)
from montage_studio.planner import Impact, Preferences, Sync, make_plan
from montage_studio.presentation import validate_presentation

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
BASE_STYLE = {"style": "cinematic", "grade": 0.38, "accent": 0.34}


def _shot(index, anchor_frame):
    events = [{"id": str(index + 1), "role": "kill",
               "match_time": float(index * 10),
               "source_frame": anchor_frame,
               "output_frame": anchor_frame}]
    return {
        "shot_id": f"shot-{index + 1:03d}",
        "source_start": max(0, anchor_frame - 120),
        "source_end": anchor_frame + 120,
        "output_start": index * 240,
        "output_end": index * 240 + 240,
        "anchor_event": events[0]["id"],
        "anchor_output": index * 240 + 120,
        "events": events,
        "camera": {"scene_keyframes": [
            {"time": 0.0, "yaw": 10.0, "zoom": 4.0, "fov": 0.0}]},
        "grade": 0.28, "climax_aligned": index == 2,
    }


def _plan():
    return {
        "schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
        "duration_frames": 720, "output_mode": "horizontal",
        "shots": [_shot(0, 120), _shot(1, 360), _shot(2, 600)],
        "beat_frames": list(range(0, 720, 30)),
        "music_analysis": {"bpm": 120.0, "tempo_map": [[0.0, 120.0]]},
        "climax_analysis": {"method": "ENERGY_RISE_PLATEAU",
                            "drop_time": 10.0, "energy": [0.5] * 24},
    }


class ConfigTest(unittest.TestCase):
    def test_defaults_and_env(self):
        with patch.dict(os.environ, {}, clear=True):
            config = optional_config()
        self.assertTrue(config["beat_this"])
        self.assertTrue(config["pyscenedetect"])
        self.assertFalse(config["ollama_presentation"])
        with patch.dict(os.environ,
                        {"MONTAGE_BEAT_THIS": "0",
                         "MONTAGE_OLLAMA_PRESENTATION": "1",
                         "MONTAGE_OLLAMA_MODEL": "qwen3:1.7b"},
                        clear=True):
            config = optional_config()
        self.assertFalse(config["beat_this"])
        self.assertTrue(config["ollama_presentation"])
        self.assertEqual(config["ollama_model"], "qwen3:1.7b")

    def test_invalid_values_disable_safely(self):
        with patch.dict(os.environ, {}, clear=True):
            config = optional_config({"optional_tools": {
                "ollama_presentation": True,
                "ollama_model": "bad model;rm",
                "beat_this_checkpoint": "https://example.invalid/x",
                "beat_this_device": "tpu"}})
        self.assertFalse(config["ollama_presentation"])
        self.assertFalse(config["beat_this"])
        self.assertEqual(config["beat_this_device"], "cpu")


class BeatThisTest(unittest.TestCase):
    def test_validate_result(self):
        beats = [i * 0.5 for i in range(16)]
        result = validate_beat_result(beats, [0.0, 2.01, 4.0], 8.0)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["bpm"], 120.0, places=3)
        self.assertEqual(result["downbeats"], [0.0, 2.0, 4.0])
        self.assertIsNone(validate_beat_result([0.1], [0.1], 8.0))
        self.assertIsNone(validate_beat_result(beats, [0.24], 8.0))
        self.assertIsNone(validate_beat_result(
            [float("nan")] * 8, [0.0], 8.0))

    def test_absent_package_falls_back(self):
        def missing(name):
            raise ImportError(name)
        result, report = analyze_beat_this(
            "music.wav", "ffmpeg", 8.0, 0.0,
            {"beat_this": True}, importer=missing)
        self.assertIsNone(result)
        self.assertEqual(report["status"], "NOT_INSTALLED")

    def test_disabled(self):
        result, report = analyze_beat_this(
            "music.wav", "ffmpeg", 8.0, 0.0, {"beat_this": False})
        self.assertIsNone(result)
        self.assertEqual(report["status"], "DISABLED")

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_mocked_success_and_invalid_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp) / "music.wav"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=440:duration=8", str(music)],
                check=True)
            beats = [i * 0.5 for i in range(16)]
            result, report = analyze_beat_this(
                music, FFMPEG, 8.0, 0.0, {"beat_this": True},
                runner=lambda path, cfg: (beats, [0.0, 2.0, 4.0, 6.0]))
            self.assertEqual(report["status"], "USED")
            self.assertEqual(len(result["downbeats"]), 4)
            result, report = analyze_beat_this(
                music, FFMPEG, 8.0, 0.0, {"beat_this": True},
                runner=lambda path, cfg: ([0.1], [0.1]))
            self.assertIsNone(result)
            self.assertEqual(report["status"], "INVALID_OUTPUT")


class PlannerDownbeatTest(unittest.TestCase):
    def _events(self):
        return [Impact("1", 30.0, 1800, "kill"),
                Impact("2", 60.0, 3600, "kill")]

    def test_no_downbeats_unchanged(self):
        sync = Sync(0.0, 0.0, 100.0, 100.0)
        plain = make_plan(self._events(), sync, 60 * 120,
                          [i * 0.5 for i in range(120)], 60 * 60,
                          Preferences())
        empty = make_plan(self._events(), sync, 60 * 120,
                          [i * 0.5 for i in range(120)], 60 * 60,
                          Preferences(), downbeat_times=[])
        self.assertEqual(
            [(s["output_start"], s["output_end"])
             for s in plain["shots"]],
            [(s["output_start"], s["output_end"])
             for s in empty["shots"]])
        self.assertEqual(plain["downbeat_frames"], [])

    def test_downbeats_recorded_and_finale_biased(self):
        sync = Sync(0.0, 0.0, 100.0, 100.0)
        plan = make_plan(self._events(), sync, 60 * 120,
                         [i * 0.5 for i in range(120)], 60 * 60,
                         Preferences(),
                         downbeat_times=[i * 2.0 for i in range(30)])
        self.assertEqual(plan["beat_alignment"]["downbeat_count"], 30)
        self.assertTrue(plan["downbeat_frames"])


class SceneMotionTest(unittest.TestCase):
    def test_absent_package(self):
        def missing(name):
            raise ImportError(name)
        motion, report = measure_scene_motion(
            _plan(), "recording.mp4", {"pyscenedetect": True},
            importer=missing)
        self.assertIsNone(motion)
        self.assertEqual(report["status"], "NOT_INSTALLED")

    def test_mocked_measurement_feeds_judgment(self):
        plan = _plan()
        for shot in plan["shots"]:
            shot["source_file"] = "recording.mp4"
            shot["source_start"] = shot["output_start"]
            shot["source_end"] = shot["output_end"]
        motion, report = measure_scene_motion(
            plan, "recording.mp4", {"pyscenedetect": True},
            detector=lambda path, det: [(2.0, 4.0)],
            sampler=lambda cv2, path, start, end: 0.9)
        self.assertEqual(report["status"], "USED")
        self.assertEqual(set(motion), {"shot-001", "shot-002", "shot-003"})
        plan["scene_motion"] = motion
        judgment = build_auto_judgment(plan)
        self.assertTrue(all(row["motion"] is not None
                            for row in judgment["shots"]))


class OllamaPresentationTest(unittest.TestCase):
    def _choice(self):
        return {"shots": [
            {"shot_id": f"shot-{i + 1:03d}", "tier": "hot",
             "grade": "unified", "transition": "dissolve",
             "callout_scale": 1.2} for i in range(3)]}

    def test_validate_choice(self):
        ids = ["shot-001", "shot-002", "shot-003"]
        self.assertIsNotNone(validate_presentation_choice(
            self._choice(), ids))
        bad = self._choice()
        bad["shots"][0]["transition"] = "rm -rf"
        self.assertIsNone(validate_presentation_choice(bad, ids))
        bad = self._choice()
        bad["shots"] = bad["shots"][:2]
        self.assertIsNone(validate_presentation_choice(bad, ids))

    def test_disabled_and_unavailable(self):
        plan = _plan()
        judgment = build_auto_judgment(plan)
        choice, report = choose_presentation_ollama(
            plan, judgment, {"ollama_presentation": False})
        self.assertIsNone(choice)
        self.assertEqual(report["status"], "DISABLED")

        def down(method, path, payload=None, timeout=10):
            raise OSError("refused")
        choice, report = choose_presentation_ollama(
            plan, judgment,
            {"ollama_presentation": True, "ollama_model": "qwen3:4b"},
            request=down)
        self.assertIsNone(choice)
        self.assertEqual(report["status"], "UNAVAILABLE")

    def test_valid_choice_applied_invalid_rejected(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)

        def fake(method, path, payload=None, timeout=10):
            if path == "/api/tags":
                return {"models": [{"name": "qwen3:4b"}]}
            return {"done": True, "model": "qwen3:4b",
                    "response": json.dumps(self._choice())}
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, effects_auto=True,
            presentation_model="qwen3:4b", ollama_request=fake)
        self.assertEqual(judgment["ollama_presentation"]["status"],
                         "USED")
        for style in styles.values():
            pres = style["presentation"]
            self.assertEqual(pres["tier"], "hot")
            self.assertEqual(pres["transition"]["name"], "dissolve")
            self.assertEqual(pres["grade"]["name"], "unified")

        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        before = [row["tier"] for row in plan["auto_judgment"]["shots"]]

        def invalid(method, path, payload=None, timeout=10):
            if path == "/api/tags":
                return {"models": [{"name": "qwen3:4b"}]}
            return {"done": True, "model": "qwen3:4b",
                    "response": "not json"}
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, effects_auto=True,
            presentation_model="qwen3:4b", ollama_request=invalid)
        self.assertEqual(judgment["ollama_presentation"]["status"],
                         "INVALID_OUTPUT")
        self.assertEqual(
            [row["tier"] for row in judgment["shots"]], before)


class AssAndTransitionTest(unittest.TestCase):
    def test_ass_document_and_filter(self):
        shot = _shot(0, 120)
        doc = production_render.ass_callout_document(
            "KILL", shot, (1920, 1080), 1.2, "/fonts/meiryo.ttc")
        # fix31 callout: small name-plate only -- ~4% of frame
        # height (1080 * 0.04 * scale 1.2 ~= 51px), bottom-left
        # (\an1 + \pos), fade only (no \move slide/pop),
        # shown for 1.2s (2.00 -> 3.20).
        self.assertNotIn("\\move(", doc)
        self.assertIn("\\an1\\pos(48,1032)", doc)
        self.assertIn("Style: Callout,Meiryo,77,", doc)  # fix43 6%+scale
        self.assertIn("Dialogue: 0,0:00:02.00,0:00:03.20,", doc)
        self.assertIn("\\fad(", doc)
        self.assertIn("Meiryo", doc)
        style = dict(BASE_STYLE, callout=True)
        vf = production_render.effect_filter(
            style, shot, fontfile="/fonts/meiryo.ttc",
            ass_path="/tmp/callout.ass")
        self.assertIn("subtitles=filename=", vf)
        self.assertNotIn("drawtext", vf)
        # No font / no ASS: drawtext fallback, then skipped.
        vf = production_render.effect_filter(
            style, shot, fontfile="/fonts/meiryo.ttc")
        self.assertIn("drawtext", vf)
        vf = production_render.effect_filter(style, shot, fontfile=None)
        self.assertNotIn("drawtext", vf)

    def test_transition_validation_and_variety(self):
        plan = _plan()
        # fix38: transitions are fade/dissolve only (fadewhite
        # removed: near-white frame) and the finale is forced
        # to fade, so names cycle fade/dissolve/fade/fade.
        plan["shots"].append(_shot(3, 840))
        plan["duration_frames"] = 960
        plan["beat_frames"] = list(range(0, 960, 30))
        judgment = build_auto_judgment(plan)
        names = [row["presentation"]["transition"]["name"]
                 for row in judgment["shots"]]
        self.assertEqual(names,
                         ["fade", "dissolve", "fade", "fade"])
        self.assertEqual(len(set(names)), 2)
        for row in judgment["shots"]:
            validate_presentation(row["presentation"])
        # fix31: an unknown / old geometric transition name is
        # never rendered as-is; it is coerced to a plain fade
        # instead of failing the production.  A malformed
        # duration still raises.
        coerced = validate_presentation(
            {"tier": "hot", "energy": 0.5, "factor": 1.0,
             "transition": {"name": "evil", "duration": 0.2}})
        self.assertEqual(coerced["transition"]["name"], "fade")
        with self.assertRaises(Exception):
            validate_presentation(
                {"tier": "hot", "energy": 0.5, "factor": 1.0,
                 "transition": {"name": "fade", "duration": 9.9}})

    def test_transition_never_covers_kill(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        transitions = production_render._plan_transitions(plan)
        self.assertIsNotNone(transitions)
        for (name, duration), shot in zip(transitions,
                                          plan["shots"][1:]):
            pre_roll = (shot["anchor_output"]
                        - shot["output_start"]) / 60
            self.assertLessEqual(duration, pre_roll - 0.10 + 1e-9)

    @unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg required")
    def test_xfade_assemble_preserves_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            segments = []
            for i, colour in enumerate(("red", "blue")):
                name = f"segment-{i:04d}.mov"
                subprocess.run(
                    [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                     f"color=c={colour}:s=320x180:r=60:d=2",
                     "-f", "lavfi", "-i",
                     "sine=frequency=440:duration=2",
                     "-t", "2", "-c:v", "libx264", "-pix_fmt",
                     "yuv420p", "-c:a", "aac", str(root / name)],
                    check=True)
                segments.append(name)
            music = root / "music.wav"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=220:duration=6", str(music)],
                check=True)
            plan = _plan()
            plan["shots"] = plan["shots"][:2]
            for i, shot in enumerate(plan["shots"]):
                shot["output_start"] = i * 120
                shot["output_end"] = i * 120 + 120
                shot["anchor_output"] = i * 120 + 60
            plan["duration_frames"] = 240
            plan["auto_judgment"] = build_auto_judgment(plan)
            candidate, qa = production_render.assemble(
                root, segments, music, plan, 0.0, FFMPEG, FFPROBE,
                lambda message: None, draft=True)
            self.assertTrue(candidate.is_file())
            self.assertAlmostEqual(qa["video_seconds"], 4.0, delta=0.2)
            self.assertIn("transitions", qa)

    def test_report_records_demucs_deferral(self):
        report = optional_report(optional_config(), [])
        self.assertEqual(report["demucs"]["status"], "NOT_INTEGRATED")


if __name__ == "__main__":
    unittest.main()
