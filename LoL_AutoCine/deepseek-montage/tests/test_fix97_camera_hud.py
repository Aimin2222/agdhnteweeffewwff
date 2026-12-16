"""fix97: trajectory-tracking camera + HUD hide (main-app port).

2026-12-15 19:50 diagnostics (the good take): 143-166 trajectory
samples/shot, victim focus_weight 0.35-0.46, pitch floor 40deg,
ollama_presentation=False.  deepseek-montage had none of the
tracking and no HUD hide, so it orbited the static kill point
with the full HUD in frame.
"""
import math
import unittest
from unittest import mock

from montage_studio import replay_film as rf


def _shot():
    return {"shot_id": "shot-001", "start": 100.0, "end": 105.2,
            "anchor_time": 104.0,
            "events": [{"time": 104.0, "killer": "Aimin",
                        "victim": "Victim",
                        "position": {"x": 5000, "y": 6000}}],
            "camera": {"scene_keyframes": [
                {"t": i * 0.1, "yaw": 0.0, "pitch": 30.0,
                 "dist": 1100.0} for i in range(53)]}}


class HudTests(unittest.TestCase):
    def test_hide_values_all_off(self):
        vals = rf.hud_hide_values()
        self.assertEqual(set(vals), set(rf.HUD_FLAGS))
        self.assertTrue(all(v is False for v in vals.values()))
        for flag in ("interfaceAll", "interfaceMinimap",
                     "interfaceKillCallouts", "healthBarChampions",
                     "floatingText", "outlineHover"):
            self.assertIn(flag, vals)

    def test_hide_readback_and_restore(self):
        state = {k: True for k in rf.HUD_FLAGS}
        state["interfaceQuests"] = None  # real client returns None

        def fake_http(method, path, payload=None, timeout=3.0):
            if method == "GET":
                return dict(state)
            state.update(payload)
            return {}

        with mock.patch.object(rf, "_http", fake_http):
            saved = rf._hide_hud(lambda m: None)
            self.assertTrue(all(state[k] is False
                                for k in rf.HUD_FLAGS))
            # unknown (None) flag saved as visible for restoration
            self.assertTrue(saved["interfaceQuests"])
            rf._restore_hud(saved, lambda m: None)
            self.assertTrue(all(state[k] is True
                                for k in rf.HUD_FLAGS))


class TrackingSequenceTests(unittest.TestCase):
    def test_focus_follows_track_not_static_point(self):
        # protagonist runs +x at 300 u/s; static target is kill point
        track = [(100.0 + i * 0.5, (4000.0 + 150.0 * i, 0.0, 6000.0))
                 for i in range(11)]
        seq = rf.build_sequence(_shot(), (5000.0, 0.0, 6000.0),
                                focus_track=track)
        pos = seq["cameraPosition"]
        # camera x moves with the protagonist (was: fixed orbit)
        self.assertGreater(pos[-1]["value"]["x"] - pos[0]["value"]["x"],
                           800.0)
        # analytic look-at: rotation aims back at the focus
        for p, r in zip(pos, seq["cameraRotation"]):
            self.assertEqual(r["value"]["z"], 0.0)
            self.assertGreaterEqual(r["value"]["y"], 40.0)

    def test_pitch_floor_40(self):
        seq = rf.build_sequence(_shot(), (5000.0, 0.0, 6000.0))
        self.assertTrue(all(r["value"]["y"] >= 40.0
                            for r in seq["cameraRotation"]))

    def test_blend_weight_peaks_at_kill(self):
        killer = [(100.0 + i, (0.0, 0.0, 0.0)) for i in range(6)]
        victim = [(100.0 + i, (1000.0, 0.0, 0.0)) for i in range(6)]
        blended = rf.blend_focus_track(killer, victim, 104.0)
        at_kill = blended[4][1][0]
        self.assertAlmostEqual(at_kill, 420.0, delta=1.0)
        self.assertLess(blended[0][1][0], 20.0)

    def test_interp_clamps_ends(self):
        track = [(10.0, (0.0, 0.0, 0.0)), (12.0, (200.0, 0.0, 0.0))]
        self.assertEqual(rf._interp_track(track, 0.0)[0], 0.0)
        self.assertEqual(rf._interp_track(track, 99.0)[0], 200.0)
        self.assertEqual(rf._interp_track(track, 11.0)[0], 100.0)


class SamplingTests(unittest.TestCase):
    def test_sample_trajectory_attach_and_record(self):
        clock = {"t": 100.0}
        state = {}

        def fake_http(method, path, payload=None, timeout=3.0):
            if path == "/liveclientdata/playerlist":
                return [{"riotIdGameName": "Aimin",
                         "championName": "Kalista"}]
            if path == "/replay/render" and method == "POST":
                state.update(payload)
                return {}
            if path == "/replay/render":
                t = clock["t"]
                return {"cameraMode": "fps", "cameraAttached": True,
                        "selectionName": state.get("selectionName"),
                        "selectionOffset": {"x": 0, "y": 0, "z": 0},
                        "cameraPosition": {
                            "x": 4000 + 300 * (t - 100), "y": 0,
                            "z": 6000}}
            if path == "/replay/playback" and method == "POST":
                if payload.get("time") is not None:
                    clock["t"] = payload["time"]
                return {}
            if path == "/replay/playback":
                clock["t"] += 0.5
                return {"time": clock["t"], "seeking": False,
                        "paused": False, "speed": 1.0}
            return {}

        rf._ROSTER_CACHE = None
        try:
            with mock.patch.object(rf, "_http", fake_http), \
                    mock.patch.object(rf.time, "sleep",
                                      lambda s: None):
                track = rf.sample_trajectory(
                    "Aimin", 100.0, 103.0, lambda m: None)
        finally:
            rf._ROSTER_CACHE = None
        self.assertEqual(state["selectionName"], "Kalista")
        self.assertGreaterEqual(len(track), 3)
        self.assertGreater(track[-1][1][0], track[0][1][0])


if __name__ == "__main__":
    unittest.main()
