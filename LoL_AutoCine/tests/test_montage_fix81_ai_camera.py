"""fix81: AI camera preset selection (DeepSeek, janetto caps).

AI picks one of eight preset names pre-filming; rules convert to
filming params under janetto-measured caps and the approved-style
ledger.  Synthetic plan + fake Ollama transport only.
"""
import copy
import json
import math
import unittest

from core.players import Player
from core.scanner import ScanResult
from montage_studio.auto_judgment import build_auto_judgment, styles_for_plan
from montage_studio.camera_presets import (
    ANGULAR_MAX, CAMERA_PRESETS, DIST_LOG_RATE_MAX, DIST_MIN,
    PITCH_MAX, PITCH_MIN, PRESET_NAMES, YAW_RATE_MAX,
    generate_preset_keys, resolve_preset, rule_suggested_preset)
from montage_studio.capture_bridge import bind_capture_arguments
from montage_studio.optional_tools import (
    presentation_schema, validate_presentation_choice)
from tests.test_montage_optional_tools import BASE_STYLE, _plan
from test_montage_studio_preview import EVENTS, SYNC, plan


def _choice(presets):
    tiers = ("quiet", "medium", "hot")
    return {"shots": [
        {"shot_id": f"shot-00{i + 1}", "tier": tiers[i],
         "lut": "warm", "transition": "dissolve",
         "transition_seconds": 0.10, "punch": 0.05,
         "slow_min_speed": 0.60, "camera_preset": presets[i]}
        for i in range(3)]}


def _fake(payload):
    def request(method, path, body=None, timeout=10):
        if path == "/api/tags":
            return {"models": [{"name": "qwen3:4b"}]}
        return {"done": True, "model": "qwen3:4b",
                "response": json.dumps(payload)}
    return request


class Fix81AiCameraTest(unittest.TestCase):
    def test_eight_presets_and_schema(self):
        self.assertEqual(len(PRESET_NAMES), 8)
        schema = presentation_schema(["shot-001"])
        props = schema["properties"]["shots"]["items"]["properties"]
        self.assertEqual(props["camera_preset"]["enum"],
                         list(PRESET_NAMES))
        self.assertIn("camera_preset",
                      schema["properties"]["shots"]["items"]["required"])

    def test_preset_trajectories_obey_janetto_caps(self):
        for name in PRESET_NAMES:
            keys = generate_preset_keys(name, kill_rel=4.0,
                                        total_dur=6.0)
            for prev, cur in zip(keys, keys[1:]):
                dt = cur["t"] - prev["t"]
                self.assertLessEqual(
                    abs(cur["yaw"] - prev["yaw"]) / dt,
                    YAW_RATE_MAX + 0.01, name)
                self.assertLessEqual(
                    math.hypot(cur["yaw"] - prev["yaw"],
                               cur["pitch"] - prev["pitch"]) / dt,
                    ANGULAR_MAX + 0.01, name)
                self.assertLessEqual(
                    abs(math.log(cur["dist"] / prev["dist"])) / dt,
                    DIST_LOG_RATE_MAX + 0.01, name)
                self.assertGreaterEqual(cur["dist"], DIST_MIN, name)
                self.assertTrue(PITCH_MIN <= cur["pitch"] <= PITCH_MAX,
                                name)

    def test_validate_rejects_unknown_preset(self):
        ids = ["shot-001", "shot-002", "shot-003"]
        rows = validate_presentation_choice(
            _choice(["orbit_left", "push_in", "low_hero"]), ids)
        self.assertEqual(rows[1]["camera_preset"], "push_in")
        bad = _choice(["orbit_left", "teleport", "low_hero"])
        self.assertIsNone(validate_presentation_choice(bad, ids))

    def test_rule_suggestion_janetto_selection(self):
        self.assertEqual(rule_suggested_preset({"is_final": True}),
                         "low_hero")
        self.assertEqual(rule_suggested_preset({"multi_kill": True}),
                         "wide_establish")
        self.assertEqual(rule_suggested_preset({"tier": "quiet"}),
                         "wide_establish")
        self.assertEqual(
            rule_suggested_preset({"climax_aligned": True}), "push_in")

    def test_ai_camera_resolved_before_filming_and_unified(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, effects_auto=True,
            presentation_model="qwen3:4b",
            ollama_request=_fake(_choice(
                ["orbit_left", "orbit_right", "low_hero"])))
        self.assertEqual(
            judgment["ollama_presentation"]["status"], "USED")
        first, second, finale = plan["shots"]
        self.assertEqual(first["ai_camera_preset"], "orbit_left")
        self.assertLess(first["ai_camera"]["params"]["motion_arc"], 0)
        # Opposite orbit never reverses direction (janetto).
        self.assertTrue(second["ai_camera"]["direction_unified"])
        self.assertLess(second["ai_camera"]["params"]["motion_arc"], 0)
        self.assertEqual(finale["ai_camera"]["style"], "lolnam_cinema")
        self.assertEqual(
            judgment["shots"][2]["ai_choice"]["camera_preset"],
            "low_hero")

    def test_ai_failure_clears_stale_camera(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        plan["shots"][0]["ai_camera"] = {"preset": "push_in"}

        def down(method, path, body=None, timeout=10):
            raise OSError("refused")
        styles_for_plan(plan, BASE_STYLE, effects_auto=True,
                        presentation_model="qwen3:4b",
                        ollama_request=down)
        self.assertNotIn("ai_camera", plan["shots"][0])

    def _bind(self, shot, approved):
        return bind_capture_arguments(
            shot, sync=SYNC, source_events=copy.deepcopy(EVENTS),
            scan=ScanResult(3, [], 9., True, copy.deepcopy(EVENTS)),
            player=Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                          selection_name="Ahri"),
            aliases=["Owner"], approved=approved,
            same_replay_confirmed=True)

    def test_bind_uses_ai_camera_inside_ledger(self):
        shot = copy.deepcopy(plan()["shots"][0])
        style, params, record = resolve_preset("push_in")
        shot["ai_camera"] = {**record, "params": params}
        args = self._bind(shot, {"BLUE": ["lolnam_cinema", "third",
                                          "cinema_top"]})
        self.assertEqual(args.style, "lolnam_cinema")
        self.assertIn("AIカメラ push_in", args.camera_reason)
        self.assertEqual(args.template.third_dist, 1080.0)
        self.assertEqual(args.template.elev_start, 50.0)
        self.assertEqual(args.template.dist_end, 0.92)
        # Unapproved AI style: rule camera stays, no failure.
        args = self._bind(shot, {"BLUE": ["third"]})
        self.assertEqual(args.style, "third")
        self.assertNotIn("AIカメラ", args.camera_reason)


if __name__ == "__main__":
    unittest.main()
