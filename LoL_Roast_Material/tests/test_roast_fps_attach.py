# -*- coding: utf-8 -*-
"""FPS-attach primary follow + NVENC temp-file test encode.

Regression for PC test 6 (2026-12-14): lock key R x2 and top
attach both left cameraPosition fixed (movement 0); only FPS
attach had ever moved (666).  NVENC test encode to "-f null -"
failed every variant with "Nothing was written".
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app import material as rm
from roast_app.replay_api import Player


def player():
    return Player(name="ゆーとく#omti", game_name="ゆーとく",
                  champion="アフェリオス", champion_raw="Aphelios",
                  team="CHAOS")


class FpsApi:
    def __init__(self):
        self.render_calls = []
        self.state = {"cameraMode": "top", "cameraAttached": False,
                      "selectionName": "",
                      "cameraRotation": {"x": 0.0, "y": -56.0,
                                         "z": 0.0},
                      "cameraPosition": {"x": 13243.0, "y": 1911.0,
                                         "z": 11945.0}}

    def set_playback(self, **fields):
        return {}

    def playback(self):
        return {"time": 600.0, "paused": False, "length": 3600.0}

    def render(self):
        return dict(self.state)

    def set_render(self, **fields):
        self.render_calls.append(fields)
        if fields.get("cameraMode") == "fps":
            self.state.update(
                cameraMode="fps", cameraAttached=True,
                selectionName=fields.get("selectionName", ""))
        return {}


class FpsAttachTest(unittest.TestCase):
    def test_offset_is_overhead_style(self):
        self.assertEqual(rm.FPS_ATTACH_OFFSET,
                         {"x": 0.0, "y": 1911.85, "z": -1200.0})

    def test_set_fps_attach_sends_offset_and_rotation(self):
        api = FpsApi()
        with mock.patch.object(rm.time, "sleep", lambda s: None):
            rm.set_fps_attach_camera(api, player(),
                                     lambda line: None)
        sent = api.render_calls[-1]
        self.assertEqual(sent["cameraMode"], "fps")
        self.assertIs(sent["cameraAttached"], True)
        self.assertEqual(sent["selectionName"], "ゆーとく")
        self.assertEqual(sent["selectionOffset"],
                         rm.FPS_ATTACH_OFFSET)
        self.assertEqual(sent["cameraRotation"],
                         {"x": 0.0, "y": -56.0, "z": 0.0})
        self.assertIs(sent["interfaceAll"], True)

    def test_probe_prefers_fps_attach(self):
        api = FpsApi()
        moving = [(600.0, (1000.0, 1911.0, 1000.0)),
                  (604.0, (1600.0, 1911.0, 1400.0))]
        with mock.patch.object(
                rm, "_wait_seek_settled",
                lambda a, stop=None: {"time": 600.0}), \
                mock.patch.object(rm, "_sample_camera",
                                  return_value=moving), \
                mock.patch.object(rm.time, "sleep",
                                  lambda s: None):
            mode = rm.probe_camera_follow(
                api, player(), {"start": 600.0, "end": 616.0},
                lambda line: None, players=[player()],
                key_sender=lambda k, p: None)
        self.assertEqual(mode, "fps_attach")


class NvencTempFileTest(unittest.TestCase):
    def setUp(self):
        rm._ENCODER_CACHE.clear()
        self.addCleanup(rm._ENCODER_CACHE.clear)

    def test_test_encode_writes_real_mp4_not_null(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if "-encoders" in argv:
                return mock.Mock(stdout=" V....D h264_nvenc",
                                 returncode=0, stderr="")
            # Simulate ffmpeg writing the output file.
            Path(argv[-1]).write_bytes(b"\x00" * 1024)
            return mock.Mock(stdout="", returncode=0, stderr="")

        with mock.patch.object(rm.subprocess, "run",
                               side_effect=fake_run):
            enc, reason, _chosen = rm.detect_encoder_report("ffmpeg")
        self.assertEqual(enc, "h264_nvenc")
        test_argv = calls[1]
        self.assertNotIn("null", test_argv)
        self.assertTrue(test_argv[-1].endswith(".mp4"))
        self.assertIn("試しエンコード成功", reason)

    def test_empty_output_file_is_failure(self):
        def fake_run(argv, **kw):
            if "-encoders" in argv:
                return mock.Mock(stdout=" V....D h264_nvenc",
                                 returncode=0, stderr="")
            return mock.Mock(stdout="", returncode=0, stderr="")

        with mock.patch.object(rm.subprocess, "run",
                               side_effect=fake_run):
            enc, _reason, _chosen = rm.detect_encoder_report("ffmpeg")
        self.assertEqual(enc, "libx264")


if __name__ == "__main__":
    unittest.main()
