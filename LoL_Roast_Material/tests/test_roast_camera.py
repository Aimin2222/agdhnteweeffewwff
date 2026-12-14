# -*- coding: utf-8 -*-
"""Camera: overhead auto camera attached to the target.

Aimin (2026-12-14): no 3D camera work for roast material --
film the overhead view with the replay auto camera following
the selected champion.  That is cameraMode="top" +
cameraAttached=True + selectionName, set and read back
immediately before each segment recording.  No trajectory
sampling, no sequence keyframes.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "LoL_AutoCine"))

from roast_app import material as rm


class FakePlayer:
    name = "ゆーとく"
    riot_id = "ゆーとく#JP1"
    champion = "Aphelios"
    selection_name = "Aphelios"
    team = "RED"

    def aliases(self):
        return {"ゆーとく", "aphelios"}

    def label(self):
        return "[RED] アフェリオス - ゆーとく"


class FakeApi:
    def __init__(self, state=None):
        self.calls = []
        self.state = state or {
            "cameraMode": "top", "cameraAttached": True,
            "selectionName": "Aphelios",
            "cameraPosition": {"x": 1, "y": 2, "z": 3},
        }

    def set_render(self, **kw):
        self.calls.append(("set_render", kw))

    def set_playback(self, **kw):
        self.calls.append(("set_playback", kw))

    def render(self):
        self.calls.append(("render",))
        return dict(self.state)


class AutoOverheadCameraTest(unittest.TestCase):
    def test_film_segment_attaches_top_camera_then_records(self):
        api = FakeApi()
        logs = []
        with mock.patch(
                "montage_studio.sequence_capture.clear_sequence",
                side_effect=lambda a: api.calls.append(("clear",))), \
                mock.patch(
                "montage_studio.game_recording.record_game_take",
                side_effect=lambda *a, **k: api.calls.append(
                    ("record", a[2], a[3]))):
            rm.film_segment(api, FakePlayer(),
                            {"start": 100.0, "end": 116.0},
                            "scene.webm", logs.append)
        kinds = [c[0] for c in api.calls]
        self.assertEqual(
            kinds, ["clear", "set_playback", "set_render", "render",
                    "record"])
        self.assertEqual(api.calls[1][1]["time"], 100.0)
        render_kw = api.calls[2][1]
        self.assertEqual(render_kw["cameraMode"], "top")
        self.assertIs(render_kw["cameraAttached"], True)
        self.assertEqual(render_kw["selectionName"], "Aphelios")
        self.assertEqual(render_kw["selectionOffset"],
                         {"x": 0.0, "y": 0.0, "z": 0.0})
        self.assertIs(render_kw["interfaceAll"], True)
        self.assertEqual(api.calls[4], ("record", 100.0, 116.0))
        self.assertTrue(any("オートカメラ（俯瞰）設定OK" in line
                            for line in logs))

    def test_unattached_readback_fails_loudly(self):
        api = FakeApi(state={"cameraMode": "top",
                             "cameraAttached": False,
                             "selectionName": "Aphelios"})
        with self.assertRaises(rm.RoastMaterialError):
            rm.set_auto_overhead_camera(
                api, FakePlayer(), lambda line: None,
                attempts=2, interval=0)

    def test_wrong_selection_readback_fails_loudly(self):
        api = FakeApi(state={"cameraMode": "top",
                             "cameraAttached": True,
                             "selectionName": "Annie"})
        with self.assertRaises(rm.RoastMaterialError):
            rm.set_auto_overhead_camera(
                api, FakePlayer(), lambda line: None,
                attempts=1, interval=0)


if __name__ == "__main__":
    unittest.main()
