"""fix236: camera jump default = keyframe step (frame skip
to another angle), not continuous fast rotation.

Aimin: the fix229 continuous whip felt bad; janetto-style
is likely skipping frames to a different angle at a
keyframe.  Default transition=cut switches yaw/pitch/dist
in one key step with no intermediate keys and no render
filter.  blur/flash keep the step and add only a short
render window when the AI explicitly declares them; whip
(the old continuous move) survives only as an explicit AI
choice.  camera_jumps stays optional, no pass/fail gate,
rotation caps stay abolished."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import replay_film as rf
from montage_studio.camera_presets import (
    apply_camera_jumps, apply_rate_limits,
    compute_velocity_profile, generate_preset_keys,
    normalize_camera_jumps, resolve_camera_jump_times)


def _keys():
    return apply_rate_limits(generate_preset_keys(
        "orbit_left", 2.0, 5.0, 60, dist_mult=1.0))


def _applied(raw_list):
    jumps, dropped = normalize_camera_jumps(raw_list)
    resolved, _ = resolve_camera_jump_times(
        jumps, kill_rel=2.0, total_dur=5.0)
    keys, records = apply_camera_jumps(_keys(), resolved)
    return jumps, dropped, keys, records


def _yaw_steps(keys):
    return [abs(keys[i]["yaw"] - keys[i - 1]["yaw"])
            for i in range(1, len(keys))]


class NormalizeTransition(unittest.TestCase):
    def test_default_is_cut_step_duration_zero(self):
        jumps, dropped = normalize_camera_jumps([
            {"trigger": "kill", "offset_s": 0,
             "duration_s": 0.3, "yaw_delta_deg": 90}])
        self.assertEqual(dropped, [])
        self.assertEqual(jumps[0]["transition"], "cut")
        self.assertEqual(jumps[0]["duration_s"], 0.0)

    def test_blur_flash_short_window_clamped(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "kill", "transition": "blur",
             "yaw_delta_deg": 90},
            {"trigger": "beat", "offset_s": 3.0,
             "transition": "flash", "duration_s": 9,
             "yaw_delta_deg": -45}])
        self.assertEqual(jumps[0]["duration_s"], 0.12)
        self.assertEqual(jumps[1]["duration_s"], 0.20)

    def test_whip_only_when_explicit(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "kill", "transition": "whip",
             "duration_s": 9, "yaw_delta_deg": 90}])
        self.assertEqual(jumps[0]["transition"], "whip")
        self.assertEqual(jumps[0]["duration_s"], 0.5)

    def test_bad_transition_coerced_named_not_gate(self):
        jumps, dropped = normalize_camera_jumps([
            {"trigger": "kill", "transition": "spin",
             "yaw_delta_deg": 90}])
        self.assertEqual(len(jumps), 1)
        self.assertEqual(jumps[0]["transition"], "cut")
        self.assertTrue(any("bad_transition" in d
                            for d in dropped))

    def test_not_using_jumps_still_valid(self):
        self.assertEqual(normalize_camera_jumps(None), ([], []))
        self.assertEqual(normalize_camera_jumps([]), ([], []))


class KeyframeStep(unittest.TestCase):
    def test_default_step_no_intermediate_keys(self):
        _, _, keys, records = _applied([
            {"trigger": "kill", "offset_s": 0,
             "yaw_delta_deg": 90, "pitch_deg": 35,
             "dist_mult": 0.8}])
        base = _keys()
        self.assertFalse(any(k.get("whip") for k in keys))
        cuts = [k for k in keys if k.get("jump_cut")]
        self.assertEqual(len(cuts), 1)
        self.assertAlmostEqual(cuts[0]["t"], 2.0, places=3)
        self.assertEqual(cuts[0]["cam_jump"], "cut")
        idx = keys.index(cuts[0])
        # previous key: none of the shift; cut key: all of it
        self.assertAlmostEqual(keys[idx - 1]["yaw"],
                               base[idx - 1]["yaw"], places=2)
        self.assertAlmostEqual(
            keys[idx]["yaw"] - base[idx]["yaw"], 90.0, places=2)
        self.assertAlmostEqual(keys[idx]["pitch"], 35.0,
                               places=2)
        self.assertAlmostEqual(
            keys[idx]["dist"] / base[idx]["dist"], 0.8,
            delta=0.01)
        # exactly one big step, everything else normal motion
        steps = sorted(_yaw_steps(keys), reverse=True)
        self.assertGreater(steps[0], 89.0)
        self.assertLess(steps[1], 2.0)
        rec = records[0]
        self.assertEqual(rec["transition"], "cut")
        self.assertTrue(rec["step"])
        self.assertEqual(rec["intermediate_keys"], 0)
        self.assertEqual(rec["duration_s"], 0.0)
        self.assertEqual(rec["motion_blur"], "none")
        self.assertAlmostEqual(rec["step_yaw_deg"], 90.0)
        self.assertIsNone(rec["peak_yaw_rate_deg_s"])
        self.assertLess(rec["prev_key_t"], rec["key_t"])
        # intentional step is not counted as flicker
        profile = compute_velocity_profile(keys)
        self.assertEqual(profile["velocity_change_frames"], 0)
        self.assertLess(profile["max_velocity_deg_per_s"], 20.0)

    def test_blur_and_flash_still_step(self):
        for transition in ("blur", "flash"):
            _, _, keys, records = _applied([
                {"trigger": "kill", "offset_s": 0,
                 "transition": transition,
                 "yaw_delta_deg": 90}])
            self.assertFalse(any(k.get("whip") for k in keys))
            self.assertEqual(
                [k["cam_jump"] for k in keys
                 if k.get("jump_cut")], [transition])
            self.assertGreater(max(_yaw_steps(keys)), 89.0)
            self.assertTrue(records[0]["step"])

    def test_explicit_whip_keeps_continuous_move(self):
        _, _, keys, records = _applied([
            {"trigger": "kill", "offset_s": 0,
             "transition": "whip", "duration_s": 0.3,
             "yaw_delta_deg": 90}])
        self.assertTrue(any(k.get("whip") for k in keys))
        self.assertFalse(any(k.get("jump_cut") for k in keys))
        self.assertLess(max(_yaw_steps(keys)), 30.0)
        self.assertFalse(records[0]["step"])
        self.assertEqual(records[0]["motion_blur"],
                         "whip_window")
        self.assertGreater(
            records[0]["peak_yaw_rate_deg_s"], 100.0)

    def test_cumulative_steps_and_mixed(self):
        _, _, keys, records = _applied([
            {"trigger": "time", "offset_s": 1.0,
             "yaw_delta_deg": 60},
            {"trigger": "time", "offset_s": 3.0,
             "transition": "whip", "duration_s": 0.3,
             "yaw_delta_deg": -60}])
        self.assertEqual(len(records), 2)
        self.assertAlmostEqual(keys[-1]["yaw"],
                               _keys()[-1]["yaw"], places=2)


class RenderFilter(unittest.TestCase):
    def _filter(self, raw):
        _, _, _, records = _applied([raw])
        shot = {"camera": {"camera_jumps":
                           {"records": records}}}
        return oc._cam_jump_filter(shot)

    def test_cut_adds_no_filter(self):
        self.assertIsNone(self._filter(
            {"trigger": "kill", "yaw_delta_deg": 90}))

    def test_blur_window_straddles_step(self):
        f = self._filter({"trigger": "kill",
                          "transition": "blur",
                          "yaw_delta_deg": 90})
        self.assertIn("tmix=frames=3", f)
        self.assertIn("between(t\\,1.940\\,2.060)", f)

    def test_flash_gaussian_at_step(self):
        f = self._filter({"trigger": "kill",
                          "transition": "flash",
                          "yaw_delta_deg": 90})
        self.assertIn("eq=brightness=", f)
        self.assertIn("(t-2.000)", f)
        self.assertNotIn("tmix", f)

    def test_whip_window_and_legacy_record(self):
        f = self._filter({"trigger": "kill",
                          "transition": "whip",
                          "duration_s": 0.3,
                          "yaw_delta_deg": 90})
        self.assertIn("between(t\\,2.000\\,2.300)", f)
        legacy = {"camera": {"camera_jumps": {"records": [
            {"at_s": 2.0, "duration_s": 0.3,
             "motion_blur": "whip_window"}]}}}
        self.assertIn("tmix", oc._cam_jump_filter(legacy))
        self.assertIs(oc._whip_blur_filter, oc._cam_jump_filter)


class FilmingSequence(unittest.TestCase):
    def _sequence(self, keys):
        shot = {"shot_id": "shot-001", "start": 100.0,
                "end": 105.0,
                "camera": {"scene_keyframes": keys}}
        logs = []
        seq = rf.build_sequence(shot, (0, 0, 0),
                                progress=logs.append)
        return seq, logs

    def test_step_survives_smoothing_one_frame(self):
        _, _, keys, _ = _applied([
            {"trigger": "kill", "offset_s": 0,
             "yaw_delta_deg": 90, "pitch_deg": 35,
             "dist_mult": 0.8}])
        seq, logs = self._sequence(keys)
        rot = seq["cameraRotation"]
        steps = [(abs(rot[i]["value"]["x"]
                      - rot[i - 1]["value"]["x"]),
                  rot[i]["time"] - rot[i - 1]["time"])
                 for i in range(1, len(rot))]
        biggest, dt = max(steps)
        self.assertGreater(biggest, 89.0)
        # adjacent filmed keys: frame skip, not a ramp
        self.assertLessEqual(dt, 0.02)
        self.assertTrue(any(
            "[CAM-JUMP]" in l and "transition=cut" in l
            for l in logs))
        self.assertFalse(any("[CAM-WHIP]" in l for l in logs))

    def test_step_survives_restored_rate_caps(self):
        _, _, keys, _ = _applied([
            {"trigger": "kill", "offset_s": 0,
             "yaw_delta_deg": 90}])
        os.environ["MONTAGE_CAMERA_RATE_LIMIT"] = "1"
        try:
            seq, _ = self._sequence(keys)
        finally:
            del os.environ["MONTAGE_CAMERA_RATE_LIMIT"]
        rot = seq["cameraRotation"]
        biggest = max(
            abs(rot[i]["value"]["x"] - rot[i - 1]["value"]["x"])
            for i in range(1, len(rot)))
        self.assertGreater(biggest, 89.0)

    def test_explicit_whip_logs_cam_whip(self):
        _, _, keys, _ = _applied([
            {"trigger": "kill", "offset_s": 0,
             "transition": "whip", "duration_s": 0.3,
             "yaw_delta_deg": 90}])
        seq, logs = self._sequence(keys)
        rot = seq["cameraRotation"]
        rates = [abs(rot[i]["value"]["x"]
                     - rot[i - 1]["value"]["x"])
                 / (rot[i]["time"] - rot[i - 1]["time"])
                 for i in range(1, len(rot))]
        self.assertGreater(max(rates), 100.0)
        self.assertTrue(any("[CAM-WHIP]" in l for l in logs))
        self.assertFalse(any("[CAM-JUMP]" in l for l in logs))

    def test_no_jump_no_jump_log(self):
        seq, logs = self._sequence(_keys())
        self.assertFalse(any("[CAM-JUMP]" in l for l in logs))
        self.assertFalse(any("[CAM-WHIP]" in l for l in logs))


class Wiring(unittest.TestCase):
    def test_solve_camera_records_step(self):
        plan = {"shots": [{
            "shot_id": "shot-001", "start": 100.0, "end": 105.0,
            "anchor_time": 102.0, "output_start": 0.0,
            "ai_camera_preset": "orbit_left",
            "ai_camera_distance_mult": 1.0,
            "ai_camera_jumps": [{"trigger": "kill",
                                 "offset_s": 0,
                                 "yaw_delta_deg": 90}],
            "camera": {}, "events": []}],
            "music": {"beats": [i * 0.5 for i in range(40)],
                      "downbeats": [i * 2.0 for i in range(10)]}}
        out = oc.solve_camera_for_shots(
            plan, {"ai_required": True, "fps": 60})
        shot = out["shots"][0]
        records = shot["camera"]["camera_jumps"]["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["transition"], "cut")
        self.assertTrue(records[0]["step"])
        keys = shot["camera"]["scene_keyframes"]
        self.assertTrue(any(k.get("jump_cut") for k in keys))
        self.assertFalse(any(k.get("whip") for k in keys))

    def test_shot_prompt_material_and_budget(self):
        kills = [{"time": 100 + i * 60, "skillshot": True,
                  "multi_kill_count": 1, "killer": "LeeSin",
                  "victim": "X"} for i in range(9)]
        gp = {"kill_order": list(range(9)),
              "edit_plan": [{}] * 9, "mood": "hot",
              "neg_profile": ["neg_no_shake", "neg_no_flash",
                              "neg_no_extra_fx"],
              "dominant_color_plan": ["violet"] * 9,
              "finale_style": "x"}
        prompt = ad.build_shot_prompt(
            gp, kills, 0, [], progress=lambda *a: None)
        self.assertIn("camera_jumps", prompt)
        self.assertIn("transition:cut/blur/flash/whip", prompt)
        self.assertIn("既定cut", prompt)
        self.assertLessEqual(
            ad.prompt_stats(prompt)["est_tokens"], 5000)


if __name__ == "__main__":
    unittest.main()
