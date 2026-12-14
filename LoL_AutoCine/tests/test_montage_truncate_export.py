"""Truncate-and-export: clip runs out / shot fails / music ends.

Aimin's rule (2026-12-11): 「クリップがなくなったところで終わりで
いいんじゃない？書き出しして」 -- when a filmed clip is too short or
a shot cannot be filmed, finish and export up to the completed shots
instead of stopping the whole production.  The music likewise only
has to cover the video; when the music ends first, the video ends
there.  Identity/approval checks are not truncation reasons, and a
failure on the first shot (nothing to export) still stops.

Synthetic fixtures only (no real player names).
"""
import copy
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import media, production
from montage_studio.live_capture import (
    Backend, capture_shots, capture_shots_with_multiangle)
from montage_studio.planner import PlanError, truncate_plan
from montage_studio.production import produce, _json_read
from test_montage_studio_preview import BEATS, EVENTS, pulses, plan

OPTS = {"scope": "all", "confirmed_same_replay": True,
        "confirmed_exclusive": True, "approved": {"BLUE": ["third"]}}


def roster():
    return [Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                   selection_name="Ahri")] + [
        Player(i, f"Other{i}", f"Other{i}#X", "", f"Champ{i}",
               "ORDER" if i < 5 else "CHAOS",
               selection_name=f"Champ{i}") for i in range(1, 10)]


class FakeAPI:
    def __init__(self):
        self.pb = {"time": 1.0, "length": 9.0, "paused": True,
                   "speed": 1.0, "seeking": False}
        self.state = {"selectionName": "Ahri", "cameraMode": "top",
                      "cameraAttached": True,
                      "selectionOffset": {"x": 0., "y": 0., "z": 0.},
                      "cameraRotation": {"x": 0., "y": 50., "z": 0.},
                      "fieldOfView": 65.}
        self.closed = False

    def playback(self):
        return copy.deepcopy(self.pb)

    def render(self):
        return copy.deepcopy(self.state)

    def set_playback(self, **values):
        self.pb.update(values)

    def set_render(self, **values):
        self.state.update(values)

    def seek(self, time):
        self.pb["time"] = time
        return time

    def playerlist(self):
        return roster()

    def close(self):
        self.closed = True


class FakeSource:
    def start(self):
        pass

    def stop(self):
        pass


def hand_plan():
    p = plan()
    # fix63 standard takes: an ordinary single-kill shot may
    # have no >=18-frame cutaway range outside the protected
    # kill window, so capture_selection would HOLD it.  This
    # fixture is a capture-ready plan; mark shot-001 as the
    # highlight (shrunken protected window, filmable).
    p["shots"][0]["highlight"] = True
    p["capture_handoff"] = {
        "sync_anchors": {"match0": 0.0, "video0": 0.0,
                         "match1": 8.0, "video1": 8.0},
        "shots": [{"shot_id": s["shot_id"],
                   "status": "WAIT_LIVE_EVIDENCE", "reason": None}
                  for s in p["shots"]]}
    return p


class CaptureTruncationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    def _backend(self, record):
        api = FakeAPI()

        def scan(api_, player, **kw):
            api_.pb["time"] = 8.5
            return ScanResult(3, [], 9.0, True, copy.deepcopy(EVENTS))

        return Backend(api, FakeSource, scan, lambda x: x, record,
                       lambda p: None)

    def _project(self, root):
        replay = root / "match.rofl"
        replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        events = root / "events.json"
        events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}),
            encoding="utf-8")
        return {"replay": str(replay), "events_json": str(events),
                "player_aliases": ["Owner"]}

    def _record_ok(self, api, src, player, tpl, start, end, kills,
                   raw, stop, progress, audio_factory):
        n = round((end - start) * 60)
        media.call([self.ff, "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc=size=640x360:rate=60:duration={n / 60}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "3", raw])
        wav = raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            t = np.arange(round((n / 60 + .1) * 48000)) / 48000
            w.writeframes(
                (.2 * np.sin(2 * np.pi * 680 * t) * 32767)
                .astype("<i2").tobytes())
        return SimpleNamespace(
            rig=SimpleNamespace(mode="fps", fell_back=False, third=True),
            duration=n / 60, cam_errors=0,
            qa_event_times=[(k.time - start, k.time - start + .42)
                            for k in kills],
            audio_path=wav, audio_offset=.04)

    def test_short_second_clip_truncates_and_keeps_first(self):
        calls = []

        def record(*args):
            calls.append(args[7].name)
            take = self._record_ok(*args)
            if len(calls) == 2:
                # The clip ran out: far shorter than the shot.
                take.duration = 0.2
            return take

        p = hand_plan()
        self.assertEqual(len(p["shots"]), 2)
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            results = capture_shots(
                self._project(root), p, OPTS, root, self.ff, self.fp,
                backend=self._backend(record), progress=log.append)
        self.assertEqual(sorted(results), ["shot-001"])
        self.assertEqual([s["shot_id"] for s in p["shots"]], ["shot-001"])
        self.assertEqual(p["duration_frames"], 149)  # fix63 standard take
        events = p["truncation"]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "capture_failure")
        self.assertEqual(events[0]["failed_shot_id"], "shot-002")
        self.assertEqual(events[0]["failed_shot_number"], 2)
        self.assertEqual(events[0]["dropped_shot_ids"], ["shot-002"])
        self.assertIn("素材が足りません", events[0]["reason"])
        self.assertTrue(any("1ショット目までで終わりにして書き出します"
                            in m for m in log))

    def test_first_shot_failure_still_stops(self):
        def record(*args):
            raise RuntimeError("synthetic filming failure")

        p = hand_plan()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self.assertRaisesRegex(
                    RuntimeError, "synthetic filming failure"):
                capture_shots(self._project(root), p, OPTS, root,
                              self.ff, self.fp,
                              backend=self._backend(record))
        # Nothing to export: the plan is untouched, no truncation.
        self.assertEqual(len(p["shots"]), 2)
        self.assertNotIn("truncation", p)


class TruncatePlanTests(unittest.TestCase):
    def test_music_end_truncation_records_dropped_shots(self):
        p = hand_plan()
        dropped = truncate_plan(p, 1, {
            "kind": "music_end", "failed_shot_id": "shot-002",
            "failed_shot_number": 2,
            "reason": "楽曲が1ショット目の終わりで終わるため、"
                      "そこで動画も終わりにします"})
        self.assertEqual(dropped, ["shot-002"])
        self.assertEqual(p["duration_frames"], 149)  # fix63
        self.assertEqual(
            [r["shot_id"] for r in p["capture_handoff"]["shots"]],
            ["shot-001"])
        event = p["truncation"]["events"][0]
        self.assertEqual(event["original_shots"], 2)
        self.assertEqual(event["original_duration_frames"], 329)
        self.assertEqual(event["new_duration_frames"], 149)

    def test_truncate_to_zero_is_rejected(self):
        with self.assertRaises(PlanError):
            truncate_plan(hand_plan(), 0, {"kind": "music_end",
                                           "reason": "x"})


class ProduceTruncationTests(unittest.TestCase):
    """End to end: shot 2 runs out, the 1-shot montage is exported
    and the (longer) music is trimmed to the video length."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac trunc ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i",
                    "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-threads", "3", "-c:a", "aac", "-shortest",
                    cls.video])
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes((pulses(48000) * 32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}),
            encoding="utf-8")
        replay = cls.root / "match.rofl"
        replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        cls.project = {
            "schema": "AC_MONTAGE_PROJECT_V1",
            "recording": str(cls.video), "music": str(cls.music),
            "events_json": str(cls.events), "replay": str(replay),
            "player_aliases": ["Owner"],
            "sync": dict(match0=0, video0=0, match1=8, video1=8),
            "beats": BEATS, "music_duration": 10}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_produce_exports_up_to_completed_shot(self):
        helper = CaptureTruncationTests()
        helper.ff, helper.fp = self.ff, self.fp
        calls = []

        def record(*args):
            calls.append(args[7].name)
            take = helper._record_ok(*args)
            if len(calls) == 2:
                take.duration = 0.2
            return take

        backend = helper._backend(record)
        log = []
        # Production now films through the unified
        # multiangle/replayonly session (fix60/63).
        with patch.object(
                production, "capture_shots_with_multiangle",
                side_effect=lambda *a, **k: capture_shots_with_multiangle(
                    *a, backend=backend, **k)):
            out = produce(self.project, self.root / "truncated.mp4",
                          self.ff, self.fp, capture=OPTS,
                          preset="clean", progress=log.append)
        self.assertTrue(Path(out["output"]).is_file())
        manifest = _json_read(out["manifest"])
        self.assertEqual(len(manifest["segments"]), 1)
        self.assertEqual(manifest["plan"]["duration_frames"], 149)
        self.assertEqual(sorted(manifest["captures"]), ["shot-001"])
        event = manifest["plan"]["truncation"]["events"][0]
        self.assertEqual(event["kind"], "capture_failure")
        self.assertEqual(event["dropped_shot_ids"], ["shot-002"])
        self.assertEqual(out["qa"]["truncation"],
                         manifest["plan"]["truncation"])
        # Music (9s file) is trimmed to the video, not used up.
        self.assertAlmostEqual(out["qa"]["music_used_seconds"], 149 / 60)
        self.assertTrue(any("終わりにして書き出します" in m
                            for m in log))

    def test_music_ends_first_ends_video_there(self):
        # Selected music section is 4.0s but the plan runs 5.5s:
        # the video ends at the last shot inside the music instead
        # of stopping, and the rest of the track is not used.
        p = hand_plan()
        p["music_analysis"] = {"bpm": 120.0}
        p["reference_analysis"] = {}
        p["music_section"] = {"mode": "MANUAL", "start": 0.0,
                              "duration": 4.0, "reason": "合成区間"}
        log = []
        with patch.object(
                production, "prepare",
                return_value=(str(self.video), str(self.music), p,
                              self.ff, self.fp, 0.0)):
            out = produce(self.project, self.root / "music-end.mp4",
                          self.ff, self.fp, preset="clean",
                          progress=log.append)
        self.assertTrue(Path(out["output"]).is_file())
        manifest = _json_read(out["manifest"])
        self.assertEqual(len(manifest["segments"]), 1)
        self.assertEqual(manifest["plan"]["duration_frames"], 149)
        event = manifest["plan"]["truncation"]["events"][0]
        self.assertEqual(event["kind"], "music_end")
        self.assertEqual(event["dropped_shot_ids"], ["shot-002"])
        self.assertAlmostEqual(out["qa"]["music_used_seconds"], 149 / 60)
        self.assertTrue(any("楽曲が終わるため" in m for m in log))


if __name__ == "__main__":
    unittest.main()
