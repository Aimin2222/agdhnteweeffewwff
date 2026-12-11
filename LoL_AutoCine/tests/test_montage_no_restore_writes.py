"""No seek/set_render restore writes after scan or capture.

Regression for the real-machine crash (LoL client exited, no error
message) after production started.  The trial app leaves the replay
paused at 1x after scanning; our host used to additionally seek
back to the pre-scan position and write the camera state back via
set_render.  Those restore writes are removed: after scan/capture
the replay is only left paused at 1x (best effort) and the HTTP
connection is closed.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import live_capture
from montage_studio.live_capture import (
    Backend, _leave_paused, capture_shots, collect_event_export)
from montage_studio.planner import PlanError

EVENTS = [{"event_id": 1, "time": 2.0, "killer": "Owner",
           "victim": "Enemy", "assisters": []}]


def roster():
    return [Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                   selection_name="Ahri")] + [
        Player(i, f"P{i}", f"P{i}#X", "", f"C{i}", "CHAOS",
               selection_name=f"C{i}") for i in range(1, 10)]


class FakeAPI:
    def __init__(self):
        self.pb = {"time": 1.0, "length": 9.0, "paused": True,
                   "speed": 1.0, "seeking": False}
        self.state = {"selectionName": "Ahri", "cameraMode": "top",
                      "cameraAttached": True,
                      "selectionOffset": {"x": 0., "y": 0., "z": 0.},
                      "cameraRotation": {"x": 0., "y": 50., "z": 0.},
                      "fieldOfView": 65.}
        self.writes = []
        self.closed = False

    def playback(self):
        return copy.deepcopy(self.pb)

    def render(self):
        return copy.deepcopy(self.state)

    def playerlist(self):
        return roster()

    def set_playback(self, **kw):
        self.writes.append(("set_playback", kw))
        self.pb.update(kw)

    def set_render(self, **kw):
        self.writes.append(("set_render", kw))
        self.state.update(kw)

    def seek(self, t):
        self.writes.append(("seek", t))
        self.pb["time"] = t
        return t

    def close(self):
        self.closed = True

    def assert_no_restore_writes(self, test):
        kinds = [kind for kind, _ in self.writes]
        test.assertNotIn("seek", kinds)
        test.assertNotIn("set_render", kinds)
        for kind, kw in self.writes:
            if kind == "set_playback":
                test.assertEqual(kw, {"paused": True, "speed": 1.0})


def forbid(*a, **kw):
    raise AssertionError("must not be called")


class NoRestoreWritesTests(unittest.TestCase):
    def test_collect_event_export_leaves_paused_without_restore(self):
        api = FakeAPI()

        def scan(api_, player, **kw):
            # Scanner ends near the replay end, paused at 1x.
            api_.pb.update(time=8.5, paused=True, speed=1.0)
            return ScanResult(1, [], 9.0, True, copy.deepcopy(EVENTS))

        backend = Backend(api, forbid, scan, lambda x: x, forbid, forbid)
        opts = {"scope": "scan", "confirmed_same_replay": True,
                "confirmed_exclusive": True, "approved": {}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            replay = root / "a.rofl"
            replay.write_bytes(b"fixture")
            dest = root / "events.json"
            result = collect_event_export(
                {"replay": str(replay), "player_aliases": ["Owner"]},
                opts, dest, backend=backend)
            self.assertTrue(result["complete"])
            self.assertEqual(
                json.loads(dest.read_text(encoding="utf-8"))["events"],
                EVENTS)
        api.assert_no_restore_writes(self)
        # Playhead stays where the scan left it (no seek back to 1.0).
        self.assertEqual(api.pb["time"], 8.5)
        self.assertTrue(api.pb["paused"])
        self.assertEqual(api.pb["speed"], 1.0)
        self.assertTrue(api.closed)

    def test_collect_event_export_scan_failure_still_no_restore(self):
        api = FakeAPI()

        def scan(api_, player, **kw):
            api_.pb.update(time=4.0, paused=False, speed=8.0)
            raise RuntimeError("synthetic scan failure")

        backend = Backend(api, forbid, scan, lambda x: x, forbid, forbid)
        opts = {"scope": "scan", "confirmed_same_replay": True,
                "confirmed_exclusive": True, "approved": {}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            replay = root / "a.rofl"
            replay.write_bytes(b"fixture")
            with self.assertRaises(RuntimeError):
                collect_event_export(
                    {"replay": str(replay), "player_aliases": ["Owner"]},
                    opts, root / "events.json", backend=backend)
        api.assert_no_restore_writes(self)
        # Best-effort pause still applied, original error preserved.
        self.assertTrue(api.pb["paused"])
        self.assertEqual(api.pb["speed"], 1.0)
        self.assertTrue(api.closed)

    def test_capture_shots_failure_no_restore_writes(self):
        api = FakeAPI()

        def scan(api_, player, **kw):
            api_.pb.update(time=8.5, paused=True, speed=1.0)
            # Mismatched fresh scan: stops before filming.
            return ScanResult(0, [], 9.0, True, [])

        backend = Backend(api, forbid, scan, lambda x: x, forbid, forbid)
        shot = {"shot_id": "shot-001", "source_start": 0,
                "source_end": 180, "output_start": 0, "output_end": 180,
                "anchor_event": "1", "anchor_output": 90,
                "events": [{"id": "1", "role": "kill", "match_time": 1.5,
                            "source_frame": 90, "output_frame": 90}],
                "camera": {"status": "PLANNED_NOT_CAPTURED"},
                "grade": 0.3}
        plan = {"schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
                "duration_frames": 180, "beat_frames": [90],
                "shots": [shot],
                "capture_handoff": {
                    "sync_anchors": {"match0": 0.0, "video0": 0.0,
                                     "match1": 10.0, "video1": 10.0},
                    "shots": [{"shot_id": "shot-001",
                               "status": "WAIT_LIVE_EVIDENCE",
                               "reason": None}]}}
        opts = {"scope": "first", "confirmed_same_replay": True,
                "confirmed_exclusive": True,
                "approved": {"BLUE": ["third"]}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            replay = root / "match.rofl"
            replay.write_bytes(b"synthetic")
            events_json = root / "events.json"
            events_json.write_text(json.dumps(
                {"complete": True, "length": 9.0, "events": EVENTS}),
                encoding="utf-8")
            project = {"replay": str(replay),
                       "events_json": str(events_json),
                       "player_aliases": ["Owner"]}
            with patch.object(live_capture, "draft_handoff",
                              lambda p, s, r: p["capture_handoff"]):
                with self.assertRaises(PlanError):
                    capture_shots(project, plan, opts, root,
                                  "ffmpeg", "ffprobe", backend=backend)
        api.assert_no_restore_writes(self)
        self.assertTrue(api.closed)

    def test_leave_paused_swallows_dead_client(self):
        api = SimpleNamespace(
            set_playback=lambda **kw: (_ for _ in ()).throw(
                ConnectionError("client gone")))
        _leave_paused(api)  # must not raise


if __name__ == "__main__":
    unittest.main()
