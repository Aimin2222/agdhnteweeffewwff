"""fix229: AI camera whip (0.2-0.5s ultra-fast angle/
distance/height move + blur window inside one shot).
AI decides trigger/timing/destination/count or none;
program clamps + records only.  No pass/fail gate.
Rotation rate caps abolished (env/cfg restores)."""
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


class NormalizeResolve(unittest.TestCase):
    def test_missing_or_empty_is_none(self):
        self.assertEqual(normalize_camera_jumps(None), ([], []))
        self.assertEqual(normalize_camera_jumps([]), ([], []))

    def test_clamps_and_caps(self):
        jumps, dropped = normalize_camera_jumps([
            {"trigger": "kill", "offset_s": 99,
             "yaw_delta_deg": 999, "pitch_deg": 5,
             "dist_mult": 9},
            {"trigger": "beat", "offset_s": 1.0,
             "yaw_delta_deg": -45},
            {"trigger": "time", "offset_s": 3.0,
             "yaw_delta_deg": 30},
            {"trigger": "kill", "yaw_delta_deg": 10}])
        self.assertEqual(len(jumps), 3)
        self.assertEqual(jumps[0]["yaw_delta_deg"], 180.0)
        self.assertEqual(jumps[0]["pitch_deg"], 25.0)
        self.assertEqual(jumps[0]["dist_mult"], 1.6)
        self.assertIn("camera_jump_over_max3", dropped)

    def test_bad_entries_dropped_named_not_gate(self):
        jumps, dropped = normalize_camera_jumps([
            {"trigger": "nope", "yaw_delta_deg": 90},
            {"trigger": "kill"},
            "junk"])
        self.assertEqual(jumps, [])
        self.assertEqual(len(dropped), 3)

    def test_trigger_anchors(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "kill", "offset_s": 0.1,
             "yaw_delta_deg": 90},
            {"trigger": "beat", "offset_s": 3.1,
             "yaw_delta_deg": -60},
            {"trigger": "skill_hit", "offset_s": 0,
             "yaw_delta_deg": 45}])
        resolved, dropped = resolve_camera_jump_times(
            jumps, kill_rel=2.0, total_dur=5.0,
            beat_times_rel=[0.0, 1.0, 2.0, 3.0, 4.0],
            skill_hit_rel=1.2)
        self.assertEqual(dropped, [])
        by = {r["trigger"]: r for r in resolved}
        self.assertAlmostEqual(by["kill"]["at_s"], 2.1)
        self.assertAlmostEqual(by["beat"]["at_s"], 3.0)
        self.assertEqual(by["beat"]["anchor"], "beat_snapped")
        self.assertAlmostEqual(by["skill_hit"]["at_s"], 1.2)

    def test_skill_hit_proxy_and_separation(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "skill_hit", "offset_s": 0,
             "yaw_delta_deg": 90},
            {"trigger": "kill", "offset_s": 0.1,
             "yaw_delta_deg": -90}])
        resolved, dropped = resolve_camera_jump_times(
            jumps, kill_rel=2.0, total_dur=5.0)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["anchor"], "kill_proxy")
        self.assertTrue(any("too_close" in d for d in dropped))


class ApplyKeys(unittest.TestCase):
    def test_whip_move_and_record(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "kill", "offset_s": 0,
             "duration_s": 0.3,
             "yaw_delta_deg": 90, "pitch_deg": 35,
             "dist_mult": 0.8}])
        resolved, _ = resolve_camera_jump_times(
            jumps, kill_rel=2.0, total_dur=5.0)
        keys, records = apply_camera_jumps(_keys(), resolved)
        whip = [k for k in keys if k.get("whip")]
        self.assertTrue(whip)
        self.assertAlmostEqual(whip[0]["t"], 2.0, places=3)
        self.assertLessEqual(whip[-1]["t"], 2.3 + 1e-6)
        after = [k for k in keys if k["t"] > 2.3][0]
        before = [k for k in keys if k["t"] < 2.0][-1]
        self.assertGreater(after["yaw"] - before["yaw"], 89.0)
        self.assertAlmostEqual(after["pitch"], 35.0, delta=1.0)
        self.assertLess(after["dist"], before["dist"])
        # not a 1-frame cut: largest single-key step is a
        # fraction of the total, peak rate >100deg/s
        steps = [abs(keys[i]["yaw"] - keys[i - 1]["yaw"])
                 for i in range(1, len(keys))]
        self.assertLess(max(steps), 30.0)
        self.assertGreater(
            records[0]["peak_yaw_rate_deg_s"], 100.0)
        self.assertEqual(records[0]["motion_blur"],
                         "whip_window")
        profile = compute_velocity_profile(keys)
        self.assertEqual(profile["velocity_change_frames"], 0)

    def test_rotation_caps_off_and_restorable(self):
        import os
        fast = [{"t": i / 60, "yaw": i * 3.0,
                 "pitch": 40.0, "dist": 1500.0}
                for i in range(61)]
        self.assertAlmostEqual(
            apply_rate_limits(fast)[-1]["yaw"], 180.0)
        os.environ["MONTAGE_CAMERA_RATE_LIMIT"] = "1"
        try:
            self.assertAlmostEqual(
                apply_rate_limits(fast)[-1]["yaw"], 12.0)
        finally:
            del os.environ["MONTAGE_CAMERA_RATE_LIMIT"]
        # explicit cfg-style cap also restores
        self.assertAlmostEqual(
            apply_rate_limits(fast, yaw_rate_max=12.0)[-1]["yaw"],
            12.0)

    def test_no_jumps_unchanged(self):
        keys = _keys()
        out, records = apply_camera_jumps(keys, [])
        self.assertEqual(out, keys)
        self.assertEqual(records, [])
        self.assertFalse(any(k.get("whip") for k in out))

    def test_cumulative_second_jump(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "time", "offset_s": 1.0,
             "yaw_delta_deg": 60},
            {"trigger": "time", "offset_s": 3.0,
             "yaw_delta_deg": -60}])
        resolved, _ = resolve_camera_jump_times(
            jumps, kill_rel=2.0, total_dur=5.0)
        keys, records = apply_camera_jumps(_keys(), resolved)
        base = _keys()
        self.assertEqual(len(records), 2)
        self.assertAlmostEqual(keys[-1]["yaw"],
                               base[-1]["yaw"], places=2)


class FilmingSequence(unittest.TestCase):
    def _sequence(self, keys):
        shot = {"shot_id": "shot-001", "start": 100.0,
                "end": 105.0,
                "camera": {"scene_keyframes": keys}}
        logs = []
        seq = rf.build_sequence(shot, (0, 0, 0),
                                progress=logs.append)
        return seq, logs

    def test_whip_survives_smoothing_and_kinematics(self):
        jumps, _ = normalize_camera_jumps([
            {"trigger": "kill", "offset_s": 0,
             "duration_s": 0.3,
             "yaw_delta_deg": 90, "pitch_deg": 35,
             "dist_mult": 0.8}])
        resolved, _ = resolve_camera_jump_times(
            jumps, kill_rel=2.0, total_dur=5.0)
        keys, _ = apply_camera_jumps(_keys(), resolved)
        seq, logs = self._sequence(keys)
        rot = seq["cameraRotation"]
        rates = [abs(rot[i]["value"]["x"]
                     - rot[i - 1]["value"]["x"])
                 / (rot[i]["time"] - rot[i - 1]["time"])
                 for i in range(1, len(rot))]
        self.assertGreater(max(rates), 100.0)
        self.assertTrue(any("[CAM-WHIP]" in l for l in logs))

    def test_no_jump_stays_smooth(self):
        seq, logs = self._sequence(_keys())
        rot = seq["cameraRotation"]
        biggest = max(
            abs(rot[i]["value"]["x"] - rot[i - 1]["value"]["x"])
            for i in range(1, len(rot)))
        self.assertLess(biggest, 1.0)
        self.assertFalse(any("[CAM-WHIP]" in l for l in logs))


class Wiring(unittest.TestCase):
    def test_ai_field_applied_to_shot(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "camera": {}}]}
        ad._validate_and_apply(plan, {"shots": [{
            "shot_id": "shot-001",
            "camera_jumps": [{"trigger": "kill",
                              "yaw_delta_deg": 90}]}]})
        self.assertEqual(
            plan["shots"][0]["ai_camera_jumps"][0]["trigger"],
            "kill")

    def test_solve_camera_records_jump(self):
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
        self.assertAlmostEqual(records[0]["at_s"], 2.0)
        keys = shot["camera"]["scene_keyframes"]
        self.assertTrue(any(k.get("whip") for k in keys))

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
        self.assertIn("kill/beat/skill_hit/time", prompt)
        self.assertLessEqual(
            ad.prompt_stats(prompt)["est_tokens"], 5000)


if __name__ == "__main__":
    unittest.main()
