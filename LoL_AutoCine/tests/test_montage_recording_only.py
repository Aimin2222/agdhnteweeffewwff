"""Tests for input mode feature 2(a): recording-only mode.

New test file for autosync-input-modes-design.md section 2.3.
Existing tests/test_montage_*.py files are NOT edited (test-file
policy, 2026-12-09).

Recording-only mode (project["input_mode"] == "recording_only"):
no replay, no scanner events, no sync specification. The only event
source is the manual-events file, and the sync is the identity sync
Sync(0, 0, D, D) built from the recording length, so video time IS
match time. Sync / impacts() / make_plan() are unchanged.

Covers:
* prepare() in recording_only with manual kills produces a plan with
  those kills (identity sync -- video time equals match time, shot
  source_frame == match_time * 60)
* prepare() in recording_only with zero manual kills fails loudly
  (PlanError, clear message) -- no manual file, and an empty file
* prepare() in recording_only needs no events_json and no replay
  (a registered-but-missing replay path is ignored)
* a sync / clock_ocr / auto_sync specification alongside
  recording_only is rejected (contradiction, not silently ignored)
* a manual kill exactly at the end of the recording fails loudly
  (frame == total_frames); a kill past the end is warned and dropped
  (existing _manual_outcome path, outside_sync_anchors)
* a manual edit targeting a scanner event fails (no scanner events)
* notes never reach the planner in recording-only mode
* "both" (default, input_mode omitted) behaves exactly as before
* replay_only is rejected as not yet implemented (feature 2(b))
* an unknown input_mode value is rejected
* recording_only_sync() identity behaviour and its <5s rejection
* project_from_fields() mode branches (recording_only requires only
  recording/music/aliases; sync checkboxes are ignored; replay_only
  requires replay/music/aliases)
* production._snapshot() keeps input_mode / auto_sync / sync_method
  (otherwise produce() would drop them before prepare() sees them)
* production._fingerprints() is mode-aware (recording-only needs no
  events_json; both-mode still requires it)
* produce() end-to-end in recording_only with real FFmpeg synthetic
  media (recording + music + manual kills -> MP4 + manifest), and
  _load_parent() accepts the recording-only manifest (fingerprint
  check passes without events_json)
* produce() in recording_only refuses 3D capture options

What is NOT run here (needs Aimin's PC, batched later): a real
recording + real music through produce(), the Studio GUI (tkinter
-- mode radio buttons, disabled fields, hidden sync section), and
the existing 55 montage tests on the PC runner.

Run from this directory (the recording-only staging root):
    python3 tests/test_montage_recording_only.py
    python3 -m unittest discover -s tests -v
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, production, project
from montage_studio.desktop import project_from_fields
from montage_studio.planner import PlanError

# Fake ffprobe output: a 120-second recording/music file with one video
# and one audio stream. The real media.duration / media.stream run on
# this dict; only media.tools / media.probe are monkeypatched.
FAKE_PROBE = {
    "streams": [
        {"codec_type": "video", "duration": "120"},
        {"codec_type": "audio", "duration": "120"},
    ],
    "format": {"duration": "120"},
}
# A beat every 0.5s across the 120-second music section.
BEATS_120 = [0.5 * i for i in range(240)]

REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class RecordingOnlyPrepareTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write_manual(self, entries, notes=None, name="manual.json"):
        path = self.root / name
        payload = {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1",
                   "events": entries}
        if notes:
            payload["notes"] = notes
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
        return path

    def _manual_kills(self, times):
        return self._write_manual([
            {"id": f"m{i + 1}", "action": "add", "time": t,
             "killer": "PlayerA", "victim": f"Enemy{i + 1}",
             "assisters": []}
            for i, t in enumerate(times)])

    def _base_project(self, manual_path=None, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "music_start": 0,
                "beats": list(BEATS_120)}
        if manual_path is not None:
            proj["manual_events_json"] = str(manual_path)
        proj.update(overrides)
        return proj

    def _prepare(self, proj):
        messages = []
        result = project.prepare(proj, progress=messages.append)
        return result, messages

    @staticmethod
    def _shot_events(plan):
        """{event id (str): (match_time, source_frame)} over all shots."""
        out = {}
        for shot in plan["shots"]:
            for event in shot["events"]:
                out[event["id"]] = (event["match_time"],
                                    event["source_frame"])
        return out

    def test_manual_kills_produce_plan_with_identity_sync(self):
        manual = self._manual_kills([20.0, 50.0])
        (_v, _m, plan, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        # Identity sync: video time == match time, so the shot frame is
        # the match time in frames -- no conversion happened.
        self.assertEqual(shots["1000000"], (20.0, 20.0 * 60))
        self.assertEqual(shots["1000001"], (50.0, 50.0 * 60))
        self.assertEqual(plan["source_event_count"], 2)
        self.assertEqual(plan["manual_events_applied"], [1000000, 1000001])
        self.assertEqual(plan["manual_events_dropped"], [])
        self.assertEqual(plan["sync_analysis"],
                         {"method": "RECORDING_ONLY_IDENTITY",
                          "status": "VIDEO_TIME_IS_MATCH_TIME"})
        self.assertEqual(plan["input_mode"], "recording_only")
        self.assertEqual(plan["scope"], "RECORDING_PREVIEW_ONLY")
        self.assertFalse(plan["registered_replay"])
        self.assertFalse(plan["capture_handoff"]["replay_registered"])
        self.assertTrue(all(
            s["status"] == "WAIT_REPLAY"
            for s in plan["capture_handoff"]["shots"]))

    def test_zero_manual_kills_fails_loudly(self):
        empty = self._write_manual([])
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(empty))
        self.assertIn("手動キルが少なくとも1件必要です", str(ctx.exception))

    def test_no_manual_file_fails_loudly(self):
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project())
        self.assertIn("手動キルが少なくとも1件必要です", str(ctx.exception))

    def test_no_events_json_or_replay_keys_needed(self):
        # The project dict carries neither events_json nor replay.
        manual = self._manual_kills([20.0])
        proj = self._base_project(manual)
        self.assertNotIn("events_json", proj)
        self.assertNotIn("replay", proj)
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertIn("1000000", self._shot_events(plan))

    def test_stale_registered_replay_is_ignored(self):
        # A replay path left over from another mode must not block
        # recording-only production, even when the file does not exist.
        manual = self._manual_kills([20.0])
        proj = self._base_project(
            manual, replay=str(self.root / "missing.rofl"))
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertIn("1000000", self._shot_events(plan))
        self.assertFalse(plan["registered_replay"])

    def test_sync_specification_is_rejected(self):
        manual = self._manual_kills([20.0])
        for extra in (
                {"sync": {"match0": 0.0, "video0": 0.0,
                          "match1": 60.0, "video1": 60.0}},
                {"clock_ocr": {"roi": [0.4, 0.0, 0.2, 0.06],
                               "continuous_same_match": True}},
                {"auto_sync": True}):
            with self.subTest(extra=tuple(extra)), \
                    self.assertRaises(PlanError) as ctx:
                self._prepare(self._base_project(manual, **extra))
            self.assertIn("同期の指定", str(ctx.exception))

    def test_kill_exactly_at_recording_end_fails_loudly(self):
        # time == duration maps to frame == total_frames, which
        # impacts() rejects with a generic error; prepare() names it.
        manual = self._manual_kills([120.0])
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(manual))
        self.assertIn("録画の終わり", str(ctx.exception))
        self.assertIn("120.0", str(ctx.exception))

    def test_kill_past_recording_end_warned_and_dropped(self):
        manual = self._manual_kills([20.0, 130.0])
        (_v, _m, plan, _f, _fp, _s), messages = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        self.assertIn("1000000", shots)
        self.assertNotIn("1000001", shots)
        self.assertEqual(plan["manual_events_applied"], [1000000])
        self.assertEqual(plan["manual_events_dropped"], [
            {"event_id": 1000001, "time": 130.0,
             "reason": "outside_sync_anchors"}])
        warnings = [m for m in messages if "警告" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("130.0", warnings[0])

    def test_scanner_edit_without_scanner_events_fails(self):
        manual = self._write_manual([
            {"id": "m2", "action": "edit", "event_id": 1, "time": 12.0}])
        with self.assertRaises(PlanError):
            self._prepare(self._base_project(manual))

    def test_notes_do_not_affect_planning(self):
        manual = self._write_manual(
            [{"id": "m1", "action": "add", "time": 20.0,
              "killer": "PlayerA", "victim": "Enemy3", "assisters": []}],
            notes={"m1": "見逃しキル"})
        (_v, _m, plan_noted, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(manual))
        plain = self._write_manual(
            [{"id": "m1", "action": "add", "time": 20.0,
              "killer": "PlayerA", "victim": "Enemy3", "assisters": []}],
            name="plain.json")
        (_v, _m, plan_plain, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(plain))
        self.assertEqual(plan_noted["shots"], plan_plain["shots"])
        self.assertNotIn("見逃しキル",
                         json.dumps(plan_noted, ensure_ascii=False))

    def test_both_mode_unchanged(self):
        events_json = self.root / "events.json"
        events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 10.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "Enemy2",
             "victim": "PlayerA", "assisters": []}]}), encoding="utf-8")
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(events_json),
                "player_aliases": ["PlayerA"],
                "sync": {"match0": 0.0, "video0": 0.0,
                         "match1": 60.0, "video1": 60.0},
                "music_start": 0,
                "beats": list(BEATS_120)}
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertEqual(self._shot_events(plan), {"1": (10.0, 600)})
        self.assertEqual(plan["source_event_count"], 2)
        self.assertEqual(plan["sync_analysis"]["method"],
                         "MANUAL_TWO_ANCHORS")
        self.assertEqual(plan["input_mode"], "both")

    def test_replay_only_without_replay_fails_loudly(self):
        # Feature 2(b) has landed (replay-only is implemented), so the
        # old "not implemented yet" assertion is obsolete. The same
        # degenerate project (no replay, no events_json) now fails for
        # the real reason: replay-only mode needs a ROFL.
        manual = self._manual_kills([20.0])
        proj = self._base_project(manual, input_mode="replay_only")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(proj)
        self.assertIn("リプレイ（ROFL）が必要です", str(ctx.exception))

    def test_invalid_input_mode_fails(self):
        manual = self._manual_kills([20.0])
        proj = self._base_project(manual, input_mode="bogus")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(proj)
        self.assertIn("input_mode", str(ctx.exception))

    def test_recording_only_sync_is_identity(self):
        sync = project.recording_only_sync(120.0)
        self.assertEqual((sync.match0, sync.video0,
                          sync.match1, sync.video1),
                         (0.0, 0.0, 120.0, 120.0))
        self.assertEqual(sync.to_video(30.0), 30.0)
        self.assertEqual(sync.to_match(30.0), 30.0)
        # A fractional duration is frame-quantized (differs from the
        # raw duration by less than one frame) and stays identity.
        sync2 = project.recording_only_sync(120.04)
        self.assertEqual(sync2.match1, int(120.04 * 60 + 1e-6) / 60)
        self.assertEqual(sync2.to_video(30.0), 30.0)

    def test_recording_only_sync_short_recording_fails(self):
        with self.assertRaises(PlanError) as ctx:
            project.recording_only_sync(4.0)
        self.assertIn("5秒以上", str(ctx.exception))


class ProjectFromFieldsModeTestCase(unittest.TestCase):
    def _values(self, **overrides):
        values = {"recording": "C:/game.mp4", "music": "C:/bgm.mp3",
                  "events_json": "", "replay": "", "reference": "",
                  "aliases": "PlayerA", "music_start": "0",
                  "music_duration": "", "match0": "", "video0": "",
                  "match1": "", "video1": "", "clock_roi": "",
                  "clock_start": "", "clock_end": "",
                  "include_deaths": False, "auto_sync": False,
                  "auto_clock": False, "same_match": False,
                  "allow_event_scan": False, "input_mode": "both"}
        values.update(overrides)
        return values

    def test_recording_only_needs_recording_music_aliases_only(self):
        proj = project_from_fields(self._values(
            input_mode="recording_only"))
        self.assertEqual(proj["input_mode"], "recording_only")
        self.assertNotIn("sync", proj)
        self.assertNotIn("clock_ocr", proj)
        self.assertNotIn("auto_sync", proj)

    def test_recording_only_requires_each_input(self):
        for missing in ("recording", "music", "aliases"):
            with self.subTest(missing=missing), \
                    self.assertRaises(ValueError) as ctx:
                project_from_fields(self._values(
                    input_mode="recording_only", **{missing: ""}))
            self.assertIn("録画・楽曲・対象名が必要です", str(ctx.exception))

    def test_recording_only_ignores_sync_checkboxes(self):
        # Sync checkboxes left on from another mode must not leak a
        # sync specification into a recording-only project.
        proj = project_from_fields(self._values(
            input_mode="recording_only", auto_sync=True,
            same_match=True, match0="0", video0="0",
            match1="60", video1="60"))
        self.assertEqual(proj["input_mode"], "recording_only")
        self.assertNotIn("sync", proj)
        self.assertNotIn("auto_sync", proj)

    def test_both_mode_unchanged(self):
        proj = project_from_fields(self._values(
            events_json="C:/events.json", match0="0", video0="0",
            match1="60", video1="60"))
        self.assertEqual(proj["input_mode"], "both")
        self.assertEqual(proj["sync"],
                         {"match0": 0.0, "video0": 0.0,
                          "match1": 60.0, "video1": 60.0})

    def test_replay_only_requires_replay_music_aliases(self):
        with self.assertRaises(ValueError) as ctx:
            project_from_fields(self._values(input_mode="replay_only"))
        self.assertIn("リプレイ・楽曲・対象名が必要です", str(ctx.exception))
        proj = project_from_fields(self._values(
            input_mode="replay_only", replay="C:/game.rofl"))
        self.assertEqual(proj["input_mode"], "replay_only")
        self.assertNotIn("sync", proj)

    def test_invalid_input_mode_fails(self):
        with self.assertRaises(ValueError):
            project_from_fields(self._values(input_mode="bogus"))


class ProductionModeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self.addCleanup(self._tmp.cleanup)

    def _project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"]}
        proj.update(overrides)
        return proj

    def test_snapshot_keeps_mode_flags(self):
        # produce() snapshots the project first: mode flags dropped
        # there would never reach prepare(). (auto_sync was dropped
        # before this fix, so an uncached auto-sync produce() failed
        # with "choose exactly one..." -- the snapshot is the fix.)
        snap = production._snapshot(self._project(
            input_mode="recording_only", auto_sync=True,
            sync_method="AUTO_CLOCK_OCR"))
        self.assertEqual(snap["input_mode"], "recording_only")
        self.assertTrue(snap["auto_sync"])
        self.assertEqual(snap["sync_method"], "AUTO_CLOCK_OCR")

    def test_fingerprints_recording_only_needs_no_events_json(self):
        assets = production._fingerprints(
            self._project(input_mode="recording_only"))
        self.assertEqual(set(assets), {"recording", "music"})

    def test_fingerprints_both_mode_still_requires_events_json(self):
        with self.assertRaises(PlanError) as ctx:
            production._fingerprints(self._project())
        self.assertIn("素材不足", str(ctx.exception))
        events = self.root / "events.json"
        events.write_text("{}", encoding="utf-8")
        assets = production._fingerprints(
            self._project(events_json=str(events)))
        self.assertEqual(set(assets),
                         {"recording", "music", "events_json"})


@unittest.skipUnless(REAL_FFMPEG,
                     "recording-only produce() needs real FFmpeg/ffprobe")
class ProduceRecordingOnlyRealTestCase(unittest.TestCase):
    """produce() end-to-end in recording_only with real synthetic media."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(
            prefix="ac-recording-only-")
        cls.root = Path(cls._tmp.name)
        cls.ffmpeg, cls.ffprobe = media.tools()
        cls.recording = cls.root / "game.mp4"
        media.call([cls.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=1280x720:rate=30:duration=12",
                    "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=12",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(cls.recording)])
        cls.music = cls.root / "bgm.wav"
        media.call([cls.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:sample_rate=48000:duration=12",
                    str(cls.music)])
        cls.manual = cls.root / "manual.json"
        cls.manual.write_text(json.dumps(
            {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1", "events": [
                {"id": "m1", "action": "add", "time": 5.0,
                 "killer": "PlayerA", "victim": "Enemy1",
                 "assisters": []},
                {"id": "m2", "action": "add", "time": 8.0,
                 "killer": "PlayerA", "victim": "Enemy2",
                 "assisters": []}]}, ensure_ascii=False),
            encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(self.manual),
                "music_start": 0,
                "beats": [0.5 * i for i in range(24)]}

    def test_produce_recording_only_makes_mp4(self):
        output = self.root / "out.mp4"
        result = production.produce(
            self._project(), str(output), progress=lambda s: None)
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(output.is_file())
        self.assertGreater(output.stat().st_size, 0)
        plan = result["plan"]
        self.assertEqual(plan["input_mode"], "recording_only")
        self.assertEqual(plan["sync_analysis"]["method"],
                         "RECORDING_ONLY_IDENTITY")
        self.assertEqual(plan["manual_events_applied"],
                         [1000000, 1000001])
        self.assertEqual(plan["scope"], "RECORDING_PRODUCTION")
        # The manifest is a valid recording-only parent: _load_parent
        # (fingerprint check without events_json) must accept it, so
        # revise_events() stays available for this production.
        _p, _root, manifest = production._load_parent(
            result["manifest"], self.ffmpeg, self.ffprobe)
        self.assertEqual(manifest["project"]["input_mode"],
                         "recording_only")

    def test_produce_recording_only_refuses_capture(self):
        output = self.root / "out2.mp4"
        capture = {"scope": "first", "confirmed_same_replay": True,
                   "confirmed_exclusive": True,
                   "approved": {"BLUE": ["third"]}}
        with self.assertRaises(PlanError) as ctx:
            production.produce(self._project(), str(output),
                               capture=capture, progress=lambda s: None)
        self.assertIn("3D撮影はできません", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
