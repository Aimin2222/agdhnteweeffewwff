# -*- coding: utf-8 -*-
"""Camera-follow verification, fuzzy dedupe, NVENC, capture stop.

Regression for PC test 2026-12-14: fixed nexus camera, events
counted 4x, screen capture moov failure, slow CPU encode.
"""
import unittest
from unittest import mock

from roast_app import material
from roast_app.material import (
    _capture_argv, _movement, _nvenc_listed, _trajectory_at,
    encoder_args, extract_scenes, probe_camera_follow)
from roast_app.replay_api import Player, dedupe_events


def kill(t, killer="ゆーとく", victim="アニー使い", assisters=None,
         event_id=1):
    return {"EventID": event_id, "EventName": "ChampionKill",
            "EventTime": t, "KillerName": killer,
            "VictimName": victim, "Assisters": assisters or []}


class FuzzyDedupeTest(unittest.TestCase):
    def test_refired_copies_with_shifted_times_collapse(self):
        events = [kill(1643.0, event_id=1),
                  kill(1643.4, event_id=101),
                  kill(1644.0, event_id=201),
                  kill(1644.2, event_id=301,
                       assisters=["味方"])]
        out = dedupe_events(events)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["EventTime"], 1643.0)
        self.assertEqual(out[0]["Assisters"], ["味方"])

    def test_same_pair_later_stays_separate(self):
        out = dedupe_events([kill(600.0), kill(900.0, event_id=2)])
        self.assertEqual(len(out), 2)

    def test_extract_scenes_collapses_refired(self):
        player = Player(name="ゆーとく#omti", game_name="ゆーとく",
                        champion="アフェリオス",
                        champion_raw="Aphelios", team="CHAOS")
        events = [kill(1643.0 + i * 0.4, event_id=i) for i in range(4)]
        scenes = extract_scenes(events, player, [player])
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]["kind"], "kill")


class CaptureArgvTest(unittest.TestCase):
    def test_no_nostdin_so_q_can_stop_ffmpeg(self):
        argv = _capture_argv("ffmpeg", "desktop", "raw.mkv")
        self.assertNotIn("-nostdin", argv)

    def test_nvenc_args(self):
        argv = _capture_argv("ffmpeg", "desktop", "raw.mkv",
                             encoder="h264_nvenc")
        self.assertIn("h264_nvenc", argv)
        self.assertEqual(encoder_args("h264_nvenc")[1], "h264_nvenc")
        self.assertTrue(_nvenc_listed(" V....D h264_nvenc  NVIDIA"))
        self.assertFalse(_nvenc_listed(" V....D libx264"))


class FakeApi:
    def __init__(self):
        self.render_calls = []

    def set_playback(self, **fields):
        return {}

    def playback(self):
        return {"time": 600.0, "length": 3600.0}

    def render(self):
        return {"cameraMode": "top", "cameraAttached": True,
                "selectionName": "ゆーとく",
                "cameraPosition": {"x": 13243.0, "y": 1911.0,
                                   "z": 11945.0}}

    def set_render(self, **fields):
        self.render_calls.append(fields)
        return {}


def samples(*positions):
    return [(600.0 + i, pos) for i, pos in enumerate(positions)]


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.player = Player(name="ゆーとく#omti",
                             game_name="ゆーとく",
                             champion="アフェリオス",
                             champion_raw="Aphelios", team="CHAOS")
        self.segment = {"start": 600.0, "end": 616.0}
        patcher = mock.patch.object(
            material, "_wait_seek_settled",
            lambda api, stop=None: {"time": 600.0})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher2 = mock.patch.object(
            material, "set_auto_overhead_camera",
            lambda api, player, progress: {})
        patcher2.start()
        self.addCleanup(patcher2.stop)
        patcher3 = mock.patch.object(material.time, "sleep",
                                     lambda s: None)
        patcher3.start()
        self.addCleanup(patcher3.stop)

    def probe(self, sample_lists):
        sent = []
        with mock.patch.object(material, "_sample_camera",
                               side_effect=sample_lists):
            return probe_camera_follow(
                FakeApi(), self.player, self.segment,
                lambda line: None, players=[self.player],
                key_sender=lambda key, progress: sent.append(key))

    def test_lock_key_moves(self):
        # FPS attach cannot confirm on FakeApi (top readback),
        # manual lock fixed, then lock key moves.
        fixed = samples((13243.0, 1911.0, 11945.0),
                        (13243.0, 1911.0, 11945.0))
        mode = self.probe([fixed,
                           samples((1000.0, 2000.0, 1000.0),
                                   (1600.0, 2000.0, 1400.0))])
        self.assertEqual(mode, "lock")

    def test_manual_lock_preserved(self):
        moving = samples((1000.0, 2000.0, 1000.0),
                         (1600.0, 2000.0, 1400.0))
        self.assertEqual(self.probe([moving]), "manual")

    def test_attach_when_lock_fixed(self):
        fixed = samples((13243.0, 1911.0, 11945.0),
                        (13243.0, 1911.0, 11945.0))
        moving = samples((1000.0, 100.0, 1000.0),
                         (1800.0, 100.0, 1500.0))
        self.assertEqual(self.probe([fixed, fixed, moving]), "attach")

    def test_fixed_camera_raises_instead_of_filming(self):
        fixed = samples((13243.0, 1911.0, 11945.0),
                        (13243.0, 1911.0, 11945.0))
        with self.assertRaises(material.RoastMaterialError):
            self.probe([fixed, fixed, fixed])


class TrajectoryTest(unittest.TestCase):
    def test_interpolation_and_movement(self):
        points = [(0.0, (0.0, 0.0, 0.0)), (10.0, (1000.0, 0.0, 500.0))]
        self.assertEqual(_trajectory_at(points, 5.0),
                         (500.0, 0.0, 250.0))
        self.assertGreater(_movement(points), 1000.0)


if __name__ == "__main__":
    unittest.main()
