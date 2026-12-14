# -*- coding: utf-8 -*-
"""Own filming procedure: realtime capture + game-side fallback.

Regression for the 2026-12-14 PC failures:
1. camera set once + game-side recording -> camera did not follow
2. seek + camera set + game-side recording -> recording hung
   188s and the whole run failed (no fallback)

Now: realtime capture with the overhead camera attached during
playback is primary; game-side recording (no preceding seek,
stall detection) is the fallback; one segment only fails when
both paths fail.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app import material as rm
from roast_app.replay_api import Player


def player():
    return Player(name="ゆーとく", riot_id="ゆーとく#JP1",
                  champion="アフェリオス", champion_raw="Aphelios",
                  team="CHAOS", selection_name="ゆーとく")


class FakeApi:
    def __init__(self, state=None):
        self.calls = []
        self.state = state or {
            "cameraMode": "top", "cameraAttached": True,
            "selectionName": "ゆーとく",
            "cameraPosition": {"x": 1, "y": 2, "z": 3},
        }
        self.pb = {"time": 100.0, "length": 3600.0, "paused": True,
                   "speed": 1.0, "seeking": False}
        self.recording = {"recording": False}

    def set_render(self, **kw):
        self.calls.append(("set_render", kw))

    def set_playback(self, **kw):
        self.calls.append(("set_playback", kw))
        self.pb.update(kw)

    def playback(self):
        return dict(self.pb)

    def render(self):
        self.calls.append(("render",))
        return dict(self.state)

    def recording_state(self):
        return dict(self.recording)

    def set_recording(self, payload):
        self.calls.append(("set_recording", payload))
        self.recording = {"recording": bool(payload.get("recording"))}


class CameraTest(unittest.TestCase):
    def test_attach_top_camera_verified(self):
        api = FakeApi()
        logs = []
        rm.set_auto_overhead_camera(api, player(), logs.append,
                                    interval=0)
        kw = api.calls[0][1]
        self.assertEqual(kw["cameraMode"], "top")
        self.assertIs(kw["cameraAttached"], True)
        self.assertEqual(kw["selectionName"], "ゆーとく")
        self.assertTrue(any("オートカメラ（俯瞰）設定OK" in line
                            for line in logs))

    def test_unattached_readback_fails_loudly(self):
        api = FakeApi(state={"cameraMode": "top",
                             "cameraAttached": False,
                             "selectionName": "ゆーとく"})
        with self.assertRaises(rm.RoastMaterialError):
            rm.set_auto_overhead_camera(api, player(),
                                        lambda line: None,
                                        attempts=2, interval=0)


class FilmSegmentFallbackTest(unittest.TestCase):
    def test_game_failure_falls_back_to_capture(self):
        api = FakeApi()
        logs = []
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "scene-000.mp4"

            def fake_capture(api_, player_, segment, clip_path,
                             ffmpeg, progress, **kw):
                Path(clip_path).write_bytes(b"mp4")

            with mock.patch.object(
                    rm, "record_segment_game_side",
                    side_effect=rm.RoastMaterialError("game boom")), \
                    mock.patch.object(
                        rm, "capture_segment_realtime",
                        side_effect=fake_capture), \
                    mock.patch.object(
                        rm, "clip_mean_luma", return_value=90.0):
                method = rm.film_segment(
                    api, player(), {"start": 100.0, "end": 116.0},
                    clip, "ffmpeg", "ffprobe", logs.append,
                    players=[player()])
            self.assertEqual(method, "画面キャプチャ")
            self.assertTrue(clip.is_file())
            self.assertTrue(any("次の方法で撮影します" in line
                                for line in logs))

    def test_both_paths_fail_raises_with_both_reasons(self):
        api = FakeApi()
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "scene-000.mp4"
            with mock.patch.object(
                    rm, "capture_segment_realtime",
                    side_effect=rm.RoastMaterialError("cap fail")), \
                    mock.patch.object(
                        rm, "record_segment_game_side",
                        side_effect=rm.RoastMaterialError("rec fail")):
                with self.assertRaises(rm.RoastMaterialError) as ctx:
                    rm.film_segment(
                        api, player(), {"start": 0.0, "end": 16.0},
                        clip, "ffmpeg", "ffprobe", lambda line: None)
            self.assertIn("cap fail", str(ctx.exception))
            self.assertIn("rec fail", str(ctx.exception))


class GameSideRecordingTest(unittest.TestCase):
    def test_lock_then_recording_and_stall_fails_fast(self):
        """Seek, lock key, then recording request with start/end.

        A recording that never starts must fail via stall
        detection, not hang for minutes.
        """
        api = FakeApi()
        api.recording = {"recording": False}

        def never_starts(payload):
            api.calls.append(("set_recording", payload))
            # client never reports recording=True, no file appears
            api.recording = {"recording": False}
        api.set_recording = never_starts
        logs = []
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "scene-000.mp4"
            # Shrink the never-started wait via time mock: jump
            # monotonic forward on each sleep.
            real_monotonic = rm.time.monotonic
            clock = [real_monotonic()]

            def fake_sleep(seconds):
                clock[0] += 10.0
            with mock.patch.object(rm.time, "monotonic",
                                   side_effect=lambda: clock[0]), \
                    mock.patch.object(rm.time, "sleep",
                                      side_effect=fake_sleep):
                with self.assertRaises(rm.RoastMaterialError) as ctx:
                    rm.record_segment_game_side(
                        api, player(), {"start": 100.0, "end": 116.0},
                        clip, "ffmpeg", "ffprobe", logs.append,
                        players=[player()],
                        key_sender=lambda key, progress: None, mode="lock")
            self.assertIn("開始しませんでした", str(ctx.exception))
        seeks = [c for c in api.calls
                 if c[0] == "set_playback" and "time" in c[1]]
        self.assertEqual(len(seeks), 1)
        self.assertEqual(seeks[0][1]["time"], 100.0)
        starts = [c[1] for c in api.calls
                  if c[0] == "set_recording" and c[1].get("recording")]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["startTime"], 100.0)
        self.assertEqual(starts[0]["endTime"], 116.0)


if __name__ == "__main__":
    unittest.main()
