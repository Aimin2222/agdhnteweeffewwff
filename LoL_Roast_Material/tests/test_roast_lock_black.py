# -*- coding: utf-8 -*-
"""Champion lock key, black-frame rejection, NVENC reason.

Regression for PC test 5 (2026-12-14): footage pure black,
manual-follow camera movement 0, encoder stayed libx264.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app import material as rm
from roast_app.replay_api import Player


def roster():
    players = []
    for i in range(5):
        players.append(Player(name=f"青{i}", champion=f"B{i}",
                              team="ORDER"))
    for i in range(5):
        players.append(Player(name=f"赤{i}", champion=f"R{i}",
                              team="CHAOS"))
    return players


class LockKeyTest(unittest.TestCase):
    def test_blue_keys_1_to_5(self):
        players = roster()
        self.assertEqual(rm.lock_key_for(players[0], players), "1")
        self.assertEqual(rm.lock_key_for(players[4], players), "5")

    def test_red_keys_qwert(self):
        players = roster()
        self.assertEqual(rm.lock_key_for(players[5], players), "Q")
        self.assertEqual(rm.lock_key_for(players[9], players), "T")

    def test_unknown_team_raises(self):
        players = roster()
        with self.assertRaises(rm.RoastMaterialError):
            rm.lock_key_for(Player(name="x", team="?"), players)


class BlackClipTest(unittest.TestCase):
    def test_black_rejected_bright_ok(self):
        with mock.patch.object(rm, "clip_mean_luma",
                               return_value=2.0):
            with self.assertRaises(rm.RoastMaterialError):
                rm.verify_clip_not_black("x.mp4", "ffmpeg",
                                         lambda line: None)
        with mock.patch.object(rm, "clip_mean_luma",
                               return_value=80.0):
            self.assertEqual(
                rm.verify_clip_not_black("x.mp4", "ffmpeg",
                                         lambda line: None), 80.0)

    def test_film_falls_through_black_game_side(self):
        player = roster()[9]
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "scene-000.mp4"

            def fake_game(*a, **kw):
                clip.write_bytes(b"black")

            def fake_capture(*a, **kw):
                clip.write_bytes(b"bright")

            lumas = iter([1.0, 90.0])
            with mock.patch.object(
                    rm, "record_segment_game_side", fake_game), \
                    mock.patch.object(
                        rm, "capture_segment_realtime", fake_capture), \
                    mock.patch.object(
                        rm, "clip_mean_luma",
                        side_effect=lambda *a: next(lumas)):
                label = rm.film_segment(
                    object(), player, {"start": 0.0, "end": 16.0},
                    clip, "ffmpeg", "ffprobe", lambda line: None,
                    players=roster())
            self.assertEqual(label, "画面キャプチャ")


class NvencReportTest(unittest.TestCase):
    def setUp(self):
        rm._ENCODER_CACHE.clear()
        self.addCleanup(rm._ENCODER_CACHE.clear)

    def test_reason_when_not_listed(self):
        proc = mock.Mock(stdout=" V....D libx264", returncode=0)
        with mock.patch.object(rm.subprocess, "run",
                               return_value=proc):
            enc, reason, _chosen = rm.detect_encoder_report("ffmpeg")
        self.assertEqual(enc, "libx264")
        self.assertIn("h264_nvencが入っていません", reason)

    def test_fallback_variant_and_reason(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if "-encoders" in argv:
                return mock.Mock(
                    stdout=" V....D h264_nvenc", returncode=0,
                    stderr="")
            if "p5" in argv:
                return mock.Mock(stdout="", returncode=1,
                                 stderr="preset not supported")
            Path(argv[-1]).write_bytes(b"\x00" * 1024)
            return mock.Mock(stdout="", returncode=0, stderr="")

        with mock.patch.object(rm.subprocess, "run",
                               side_effect=fake_run):
            enc, reason, chosen = rm.detect_encoder_report("ffmpeg")
        self.assertEqual(enc, "h264_nvenc")
        self.assertIn("p4", chosen)
        self.assertIn("試しエンコード成功", reason)
        args = rm.encoder_args("h264_nvenc", crf=20,
                               ffmpeg="ffmpeg")
        self.assertIn("p4", args)
        self.assertEqual(args[args.index("-cq") + 1], "20")


if __name__ == "__main__":
    unittest.main()
