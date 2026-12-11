"""Tests for input mode feature 2(b): replay-only mode.

New test file for autosync-input-modes-design.md section 2.4.
Existing tests/test_montage_*.py files are NOT edited (test-file
policy, 2026-12-09) -- except the single obsolete placeholder in
test_montage_recording_only.py (test_replay_only_not_implemented_yet),
which asserted the temporary "not implemented yet" state and is
updated there to the new behaviour (see that file).

Replay-only mode (project["input_mode"] == "replay_only"):
no recording. Events come from the replay scan (events_json), the
sync is the identity sync Sync(0, 0, L, L) built from the replay
length, so match time IS the timeline, and the footage comes from 3D
filming. Sync / impacts() / make_plan() are unchanged.

Covers:
* prepare() in replay_only with scanner events produces a plan
  (identity sync -- match time equals video time, shot source_frame
  == match_time * 60, total frames from the replay length)
* prepare() in replay_only needs no recording key; a registered
  recording is ignored (never probed)
* prepare() in replay_only without a replay fails loudly; without
  events_json fails loudly; with a sync / clock_ocr / auto_sync
  specification fails loudly (contradiction, not silently ignored)
* an events export without "length" fails loudly (no replay length
  to build the sync from); a bare event list fails the same way
* a manual kill (match time) is merged into the plan; a scanner edit
  changes a scanner kill's plan time; notes never reach the planner
* a manual kill exactly at the replay end fails loudly (frame ==
  total_frames); a kill past the end is warned and dropped
* replay_only_sync() identity behaviour and its <5s rejection
* create() (recording preview) is refused in replay_only
* project_from_fields() replay_only branch (replay/music/aliases
  only; sync checkboxes are ignored) and the manual-events path
  fallback to the replay file (scan mode, no events_json yet)
* production._fingerprints() is mode-aware for replay_only
  (music + replay + events_json; no recording)
* render_segment() / render_checked() filming-only path
  (source=None): filmed MP4 as video, filmed WAV as game audio, no
  overlay; the native audio offset is applied (verified by measuring
  the rendered segment's first audio); missing capture / audio fails
* _render_bundle() in replay_only renders every shot from its filmed
  take and assembles an MP4; a shot without a take fails loudly
* a replay-only production manifest is accepted by _load_parent()
  (the _plan_check / _key replay-only paths); revise_events()
  refuses it (filming parent -- the documented limitation)
* produce() in replay_only refuses without capture options and with
  scope "scan" (filming is required, first/all only)
* "both" and "recording_only" modes still behave as before (the full
  existing suite is run together with this file)

What is NOT run here (needs Aimin's PC, batched later): real
filming (capture_shots needs Windows + LoL + the replay client),
a real ROFL + real music through produce(), the Studio GUI
(tkinter -- mode radio, disabled recording field, match-time label),
and the existing 55 montage tests on the PC runner.

Run from this directory (the replay-only staging root):
    python3 tests/test_montage_replay_only.py
    python3 -m unittest discover -s tests -v
"""

import array
import json
import math
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, production, project
from montage_studio.desktop import project_from_fields
from montage_studio.manual_add import manual_events_path_for
from montage_studio.planner import PlanError
from montage_studio.production_render import render_segment

# Fake ffprobe output: a 120-second music file with one audio stream.
# The real media.duration / media.stream run on this dict; only
# media.tools / media.probe are monkeypatched in the prepare tests.
FAKE_PROBE = {
    "streams": [
        {"codec_type": "audio", "duration": "120"},
    ],
    "format": {"duration": "120"},
}
# A beat every 0.5s across the 120-second music section.
BEATS_120 = [0.5 * i for i in range(240)]

REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

DEFAULT_KILLS = (
    (1, 600.0, "Player1", "Enemy1", []),
    (2, 900.0, "Player1", "Enemy2", ["Ally1"]),
    (3, 1200.0, "Ally1", "Enemy3", ["Player1"]),
)


def _events_doc(length=1800, kills=DEFAULT_KILLS):
    return {"schema": "AC_MONTAGE_EVENT_EXPORT_V1", "complete": True,
            "length": length,
            "events": [{"event_id": eid, "time": t, "killer": k,
                        "victim": v, "assisters": a}
                       for eid, t, k, v, a in kills]}


class ReplayOnlyPrepareTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.music = self.root / "bgm.mp3"
        self.music.write_bytes(b"")
        self.replay = self.root / "game.rofl"
        self.replay.write_bytes(b"ROFL")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps(_events_doc(), ensure_ascii=False),
            encoding="utf-8")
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
             "killer": "Player1", "victim": f"Enemy{i + 1}",
             "assisters": []}
            for i, t in enumerate(times)])

    def _base_project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "replay": str(self.replay),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["Player1"],
                "input_mode": "replay_only",
                "music_start": 0,
                "beats": list(BEATS_120)}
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

    def test_scanner_events_produce_plan_with_identity_sync(self):
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(
            self._base_project())
        self.assertIsNone(_v)
        self.assertEqual(plan["scope"], "REPLAY_ONLY_CAPTURE")
        self.assertEqual(plan["sync_analysis"]["method"],
                         "REPLAY_ONLY_IDENTITY")
        self.assertEqual(plan["sync_analysis"]["status"],
                         "MATCH_TIME_IS_TIMELINE")
        self.assertEqual(plan["input_mode"], "replay_only")
        self.assertTrue(plan["registered_replay"])
        self.assertEqual(plan["source_event_count"], 3)
        # Identity sync: match time == video time, so source_frame is
        # match_time * 60 exactly (600s -> 36000, 900s -> 54000).
        # Event 3 is an assist scene: excluded by default (kill scenes
        # only unless assists are explicitly included).
        self.assertEqual(self._shot_events(plan),
                         {"1": (600.0, 36000), "2": (900.0, 54000)})
        self.assertEqual(
            [s["status"] for s in plan["capture_handoff"]["shots"]],
            ["WAIT_LIVE_EVIDENCE"] * 2)
        self.assertEqual(plan["capture_handoff"]["sync_anchors"],
                         {"match0": 0, "video0": 0,
                          "match1": 1800.0, "video1": 1800.0})

    def test_no_recording_key_needed(self):
        # Replay-only never touches a recording; the project needs no
        # "recording" key at all.
        proj = self._base_project()
        proj.pop("recording", None)
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertEqual(plan["scope"], "REPLAY_ONLY_CAPTURE")

    def test_registered_recording_is_ignored(self):
        # A stray recording path is never probed in replay-only mode
        # (the fake probe would have been used for it in both-mode).
        recording = self.root / "stray.mp4"
        recording.write_bytes(b"not a real video")
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(
            self._base_project(recording=str(recording)))
        self.assertEqual(plan["scope"], "REPLAY_ONLY_CAPTURE")

    def test_without_replay_fails_loudly(self):
        proj = self._base_project()
        proj.pop("replay")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(proj)
        self.assertIn("リプレイ（ROFL）が必要です", str(ctx.exception))

    def test_without_events_json_fails_loudly(self):
        proj = self._base_project()
        proj.pop("events_json")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(proj)
        self.assertIn("スキャンイベント（events_json）が必要です",
                      str(ctx.exception))

    def test_sync_specification_is_rejected(self):
        for key, value in (
                ("sync", {"match0": 0.0, "video0": 0.0,
                          "match1": 60.0, "video1": 60.0}),
                ("clock_ocr", {"roi": [0.4, 0.0, 0.2, 0.06],
                               "continuous_same_match": True}),
                ("auto_sync", True)):
            proj = self._base_project(**{key: value})
            with self.assertRaises(PlanError) as ctx:
                self._prepare(proj)
            self.assertIn("同期の指定", str(ctx.exception))

    def test_events_without_length_fails_loudly(self):
        # A bare event list carries no replay length, so the identity
        # sync cannot be built.
        bare = self.root / "bare.json"
        bare.write_text(json.dumps(
            [{"event_id": 1, "time": 600.0, "killer": "Player1",
              "victim": "Enemy1", "assisters": []}]),
            encoding="utf-8")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(events_json=str(bare)))
        self.assertIn("リプレイ長（length）が必要です",
                      str(ctx.exception))
        # Same for a dict export that forgot "length".
        no_length = self.root / "no-length.json"
        doc = _events_doc()
        doc.pop("length")
        no_length.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(
                self._base_project(events_json=str(no_length)))
        self.assertIn("リプレイ長（length）が必要です",
                      str(ctx.exception))

    def test_manual_kill_in_match_time_is_applied(self):
        manual = self._manual_kills([750.0])
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(
            self._base_project(manual_events_json=str(manual)))
        self.assertEqual(plan["manual_events_applied"], [1000000])
        self.assertEqual(plan["manual_events_dropped"], [])
        events = self._shot_events(plan)
        self.assertIn("1000000", events)
        self.assertEqual(events["1000000"], (750.0, 45000))

    def test_scanner_edit_changes_plan_time(self):
        manual = self._write_manual([
            {"id": "m1", "action": "edit", "event_id": 2,
             "time": 905.0, "killer": "Player1", "victim": "Enemy2",
             "assisters": ["Ally1"]}])
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(
            self._base_project(manual_events_json=str(manual)))
        events = self._shot_events(plan)
        self.assertEqual(events["2"], (905.0, 54300))
        self.assertEqual(plan["manual_events_applied"], [2])

    def test_kill_exactly_at_replay_end_fails_loudly(self):
        manual = self._manual_kills([1800.0])
        with self.assertRaises(PlanError) as ctx:
            self._prepare(
                self._base_project(manual_events_json=str(manual)))
        self.assertIn("リプレイの終わり", str(ctx.exception))

    def test_kill_past_replay_end_warned_and_dropped(self):
        manual = self._manual_kills([1900.0])
        (_v, _m, plan, _f, _fp, _s), msgs = self._prepare(
            self._base_project(manual_events_json=str(manual)))
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(
            [d["reason"] for d in plan["manual_events_dropped"]],
            ["outside_sync_anchors"])
        self.assertTrue(any("範囲外" in m or "1900" in m for m in msgs))

    def test_notes_do_not_affect_planning(self):
        manual = self._manual_kills([750.0])
        plain = self._base_project(manual_events_json=str(manual))
        noted = self._base_project(manual_events_json=str(manual))
        # Same file, but the notes field is added on a second copy.
        manual2 = self._write_manual(
            [{"id": "m1", "action": "add", "time": 750.0,
              "killer": "Player1", "victim": "Enemy1",
              "assisters": []}],
            notes={"m1": "見逃しキル"}, name="manual-noted.json")
        noted["manual_events_json"] = str(manual2)
        (_v1, _m1, plan1, _f1, _fp1, _s1), _ = self._prepare(plain)
        (_v2, _m2, plan2, _f2, _fp2, _s2), _ = self._prepare(noted)
        self.assertEqual(plan1["shots"], plan2["shots"])
        self.assertEqual(plan1["manual_events_applied"],
                         plan2["manual_events_applied"])

    def test_create_is_refused_in_replay_only(self):
        output = self.root / "preview.mp4"
        with self.assertRaises(PlanError) as ctx:
            project.create(self._base_project(), str(output))
        self.assertIn("プレビューはありません", str(ctx.exception))

    def test_invalid_input_mode_fails(self):
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(input_mode="bogus"))
        self.assertIn("input_mode", str(ctx.exception))


class ReplayOnlySyncTestCase(unittest.TestCase):
    def test_replay_only_sync_is_identity(self):
        sync = project.replay_only_sync(1800.0)
        self.assertEqual((sync.match0, sync.video0,
                          sync.match1, sync.video1),
                         (0.0, 0.0, 1800.0, 1800.0))
        self.assertEqual(sync.to_video(600.0), 600.0)
        self.assertEqual(sync.to_match(600.0), 600.0)
        # A fractional length is frame-quantized (differs from the raw
        # length by less than one frame) and stays identity.
        sync2 = project.replay_only_sync(1800.04)
        self.assertEqual(sync2.match1, int(1800.04 * 60 + 1e-6) / 60)
        self.assertEqual(sync2.to_video(600.0), 600.0)

    def test_replay_only_sync_short_replay_fails(self):
        with self.assertRaises(PlanError):
            project.replay_only_sync(4.0)


class ProjectFromFieldsReplayOnlyTestCase(unittest.TestCase):
    def _values(self, **overrides):
        values = {"recording": "", "replay": "C:/game.rofl",
                  "music": "C:/bgm.mp3", "events_json": "",
                  "aliases": "Player1", "music_start": "0",
                  "music_duration": "", "include_deaths": False,
                  "input_mode": "replay_only", "allow_event_scan": True,
                  "auto_sync": False, "auto_clock": False,
                  "same_match": False}
        values.update(overrides)
        return values

    def test_replay_only_needs_replay_music_aliases_only(self):
        proj = project_from_fields(self._values())
        self.assertEqual(proj["input_mode"], "replay_only")
        self.assertEqual(proj["replay"], "C:/game.rofl")
        self.assertNotIn("sync", proj)
        self.assertNotIn("clock_ocr", proj)
        self.assertNotIn("auto_sync", proj)

    def test_replay_only_requires_each_input(self):
        for missing in ("replay", "music", "aliases"):
            with self.assertRaises(ValueError):
                project_from_fields(self._values(**{missing: ""}))

    def test_replay_only_ignores_sync_checkboxes(self):
        # Sync checkboxes left on from another mode are ignored, never
        # passed through as sync keys.
        proj = project_from_fields(self._values(
            auto_sync=True, auto_clock=True, same_match=True,
            match0="0", video0="0", match1="60", video1="60",
            clock_roi="0.4,0.0,0.2,0.06"))
        self.assertNotIn("sync", proj)
        self.assertNotIn("clock_ocr", proj)
        self.assertNotIn("auto_sync", proj)

    def test_both_mode_unchanged(self):
        proj = project_from_fields(self._values(
            input_mode="both", recording="C:/game.mp4",
            events_json="C:/events.json", allow_event_scan=False,
            match0="0", video0="0", match1="60", video1="60"))
        self.assertEqual(proj["input_mode"], "both")
        self.assertEqual(proj["sync"],
                         {"match0": 0.0, "video0": 0.0,
                          "match1": 60.0, "video1": 60.0})


class ManualEventsPathReplayTestCase(unittest.TestCase):
    def test_prefers_events_json_then_recording_then_replay(self):
        self.assertEqual(
            manual_events_path_for("C:/e/events.json", "C:/r.mp4",
                                   "C:/g.rofl"),
            "C:/e/events_manual.json")
        self.assertEqual(
            manual_events_path_for("", "C:/r.mp4", "C:/g.rofl"),
            "C:/manual_events.json")
        self.assertEqual(
            manual_events_path_for("", "", "C:/g.rofl"),
            "C:/g_manual.json")
        self.assertIsNone(manual_events_path_for("", "", ""))
        # Backward compatible: the third argument is optional.
        self.assertEqual(manual_events_path_for("C:/e/events.json", ""),
                         "C:/e/events_manual.json")


class ProductionReplayOnlyTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.music = self.root / "bgm.mp3"
        self.music.write_bytes(b"")
        self.replay = self.root / "game.rofl"
        self.replay.write_bytes(b"ROFL")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps(_events_doc(), ensure_ascii=False),
            encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def _project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "replay": str(self.replay),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["Player1"],
                "input_mode": "replay_only"}
        proj.update(overrides)
        return proj

    def test_snapshot_keeps_input_mode(self):
        snap = production._snapshot(self._project())
        self.assertEqual(snap["input_mode"], "replay_only")
        # No recording key survives (there is none in replay-only).
        self.assertNotIn("recording", snap)

    def test_fingerprints_replay_only(self):
        assets = production._fingerprints(self._project())
        self.assertEqual(set(assets),
                         {"music", "replay", "events_json"})

    def test_fingerprints_replay_only_needs_replay(self):
        proj = self._project()
        proj.pop("replay")
        with self.assertRaises(PlanError) as ctx:
            production._fingerprints(proj)
        self.assertIn("素材不足", str(ctx.exception))

    def test_fingerprints_replay_only_pre_scan_needs_no_events(self):
        # The pre-scan call (require_events=False) only needs music +
        # replay; events_json is about to be created by the scan.
        proj = self._project()
        proj.pop("events_json")
        assets = production._fingerprints(proj, require_events=False)
        self.assertEqual(set(assets), {"music", "replay"})

    def test_fingerprints_both_mode_still_requires_recording(self):
        proj = self._project(input_mode="both")
        with self.assertRaises(PlanError) as ctx:
            production._fingerprints(proj)
        self.assertIn("素材不足", str(ctx.exception))


# ----------------------------------------------------------------------
# Real-FFmpeg tests (filming-only render path, replay-only production)
# ----------------------------------------------------------------------

def _write_wav(path, seconds, *, sample_rate=48000, silence_first=0.0,
               freq=440.0):
    """A stereo 16-bit sine WAV; the first ``silence_first`` seconds
    are silent (this is how the capture WAV's native audio offset is
    simulated: game audio starts ``silence_first`` seconds in)."""
    frames = int(seconds * sample_rate)
    silent = int(silence_first * sample_rate)
    samples = array.array("h")
    for i in range(frames):
        if i < silent:
            samples.append(0)
        else:
            t = (i - silent) / sample_rate
            samples.append(int(12000 * math.sin(2 * math.pi * freq * t)))
    # Stereo: duplicate the mono samples.
    stereo = array.array("h")
    for value in samples:
        stereo.append(value)
        stereo.append(value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(stereo.tobytes())


def _first_seconds_peak(path, seconds=0.2, sample_rate=48000):
    """Peak |sample| in the first ``seconds`` of a WAV file."""
    with wave.open(str(path), "rb") as handle:
        raw = handle.readframes(int(seconds * sample_rate))
    values = struct.unpack(f"<{len(raw) // 2}h", raw)
    return max((abs(v) for v in values), default=0)


def _make_capture_video(path, frames, *, ffmpeg="ffmpeg"):
    """A synthetic filmed take: testsrc2, 1920x1080, 60fps."""
    import subprocess
    subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", f"testsrc2=size=1920x1080:rate=60:duration={frames / 60:.3f}",
         "-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt",
         "yuv420p", str(path)],
        check=True)


@unittest.skipUnless(REAL_FFMPEG, "ffmpeg / ffprobe が必要")
class RenderFilmingOnlyRealTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _shot(self, frames=90, start=0):
        return {"shot_id": "shot-1", "start": start,
                "end": start + frames / 60.0,
                "frames": frames, "fps": 60.0,
                "output_start": 0, "output_end": frames,
                "events": [{"id": "1", "match_time": 600.0,
                            "source_frame": 36000}]}

    def test_filming_only_path_renders_valid_segment(self):
        capture = self.root / "shot-1-capture.mp4"
        _make_capture_video(capture, 93)
        audio = self.root / "shot-1-capture.wav"
        _write_wav(audio, 2.5, silence_first=0.5)
        dst = self.root / "seg.mp4"
        render_segment(
            None, self._shot(), dst, "ffmpeg",
            {"style": "clean", "grade": 0., "accent": 0.},
            capture=capture, capture_audio=audio,
            capture_audio_offset=0.5)
        # The output is a real 90-frame segment.
        import subprocess
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames",
             "-select_streams", "v:0",
             "-show_entries", "stream=nb_read_frames",
             "-of", "csv=p=0", str(dst)],
            capture_output=True, text=True, check=True)
        self.assertEqual(int(probe.stdout.strip()), 90)

    def test_filming_only_audio_offset_is_applied(self):
        capture = self.root / "shot-1-capture.mp4"
        _make_capture_video(capture, 93)
        audio = self.root / "shot-1-capture.wav"
        # The WAV has 0.5s of silence first (native audio offset 0.5).
        _write_wav(audio, 2.5, silence_first=0.5)
        # Without the offset, the rendered segment starts silent.
        dst_off = self.root / "seg-off.mp4"
        render_segment(
            None, self._shot(), dst_off, "ffmpeg",
            {"style": "clean", "grade": 0., "accent": 0.},
            capture=capture, capture_audio=audio,
            capture_audio_offset=0.0)
        self.assertEqual(
            _first_seconds_peak(_extract_audio(dst_off, self.root)), 0)
        # With the offset, the rendered segment starts loud.
        dst_on = self.root / "seg-on.mp4"
        render_segment(
            None, self._shot(), dst_on, "ffmpeg",
            {"style": "clean", "grade": 0., "accent": 0.},
            capture=capture, capture_audio=audio,
            capture_audio_offset=0.5)
        self.assertGreater(
            _first_seconds_peak(_extract_audio(dst_on, self.root)), 5000)

    def test_filming_only_missing_capture_fails(self):
        audio = self.root / "shot-1-capture.wav"
        _write_wav(audio, 2.5, silence_first=0.5)
        with self.assertRaises(media.MediaError):
            render_segment(
                None, self._shot(), self.root / "seg.mp4", "ffmpeg",
                {"style": "clean", "grade": 0., "accent": 0.},
                capture=None, capture_audio=audio)

    def test_filming_only_missing_capture_audio_fails(self):
        capture = self.root / "shot-1-capture.mp4"
        _make_capture_video(capture, 93)
        with self.assertRaises(media.MediaError):
            render_segment(
                None, self._shot(), self.root / "seg.mp4", "ffmpeg",
                {"style": "clean", "grade": 0., "accent": 0.},
                capture=capture, capture_audio=None)


def _extract_audio(video_path, root):
    """Extract a video's audio track to a WAV (for peak checks)."""
    import subprocess
    out = root / (Path(video_path).stem + "-audio.wav")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(video_path),
         "-vn", "-ac", "1", "-ar", "48000", str(out)],
        check=True)
    return out


@unittest.skipUnless(REAL_FFMPEG, "ffmpeg / ffprobe が必要")
class RenderBundleReplayOnlyRealTestCase(unittest.TestCase):
    """_render_bundle() in replay-only + _load_parent() + the
    revise_events() filming limitation, using synthetic filmed takes
    (no real LoL client, no real ROFL)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.music = self.root / "bgm.wav"
        _write_wav(self.music, 12.0)
        self.replay = self.root / "game.rofl"
        self.replay.write_bytes(b"ROFL")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps(_events_doc(), ensure_ascii=False),
            encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def _project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "replay": str(self.replay),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["Player1"],
                "input_mode": "replay_only",
                "music_start": 0,
                "beats": [0.5 * i for i in range(24)]}

    def _fake_captures(self, plan):
        """Build synthetic filmed takes for every shot in the plan."""
        raw = {}
        for shot in plan["shots"]:
            sid = shot["shot_id"]
            n = shot["output_end"] - shot["output_start"]
            video = self.root / f"{sid}-capture.mp4"
            _make_capture_video(video, n + 3)
            audio = self.root / f"{sid}-capture.wav"
            _write_wav(audio, n / 60.0 + 1.0, silence_first=0.5)
            raw[sid] = {
                "video": video.name,
                "audio": audio.name,
                "qa": {"status": "PASS_CAPTURE_MEASUREMENT_ONLY",
                       "native_audio_offset": 0.5,
                       "mode": "real",
                       "capture_index": 0,
                       "take_index": 0,
                       "window": [0.0, n / 60.0],
                       "frames": n,
                       "fps": 60.0,
                       "duration": n / 60.0,
                       "audio_channels": 2,
                       "audio_rate": 48000,
                       "checked": {"video_frames": n + 3}},
            }
        return raw

    def _produce_via_bundle(self, plan):
        """Mirror production.produce() from _render_bundle() onwards,
        with the synthetic filmed takes instead of capture_shots."""
        out = self.root / "out.mp4"
        ffmpeg, ffprobe = media.tools()
        engine = production._engine(ffmpeg, ffprobe)
        assets = production._fingerprints(production._snapshot(
            self._project()))
        raw = self._fake_captures(plan)
        captures = production._capture_record(self.root, raw)
        plan["scope"] = "REPLAY_ONLY_CAPTURE"
        styles = {shot["shot_id"]: production.shot_style(
            {"style": "clean", "grade": 0., "accent": 0.}, shot)
            for shot in plan["shots"]}
        rows, candidate, qa = production._render_bundle(
            self.root, self._project(), plan, styles, captures, assets,
            engine, ffmpeg, ffprobe, start=0, stop=None,
            progress=lambda s: None)
        manifest = {
            "schema": production.SCHEMA,
            "status": "PASS_LOCAL_MEDIA_CANDIDATE",
            "project": production._snapshot(self._project()),
            "assets": assets,
            "engine": engine,
            "plan": plan,
            "styles": styles,
            "segments": rows,
            "captures": captures,
            "music_start": 0,
            "direction": {"requested": {"style": "clean", "grade": 0.,
                                        "accent": 0.},
                          "instruction": "", "preset": "auto"},
            "qa": qa,
            "parent": None,
            "windows_replay_capture":
                "MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN",
            "formal_montage_acceptance": False,
        }
        return production._finish(self.root, out, candidate, manifest,
                                  assets, None), qa

    def test_render_bundle_renders_every_shot_from_its_take(self):
        _v, _m, plan, _f, _fp, _s = project.prepare(self._project())
        result, qa = self._produce_via_bundle(plan)
        self.assertEqual(qa["segment_count"], len(plan["shots"]))
        self.assertEqual(qa["captured_shots"], len(plan["shots"]))
        self.assertGreater(Path(result["output"]).stat().st_size, 0)
        # The produced MP4 is the plan length (the shots' total), not
        # the full music length (the music is mixed under the shots).
        import subprocess
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-of", "csv=p=0",
             str(result["output"])],
            capture_output=True, text=True, check=True)
        self.assertAlmostEqual(float(probe.stdout.strip()),
                               plan["duration_frames"] / 60.0,
                               delta=0.2)

    def test_render_bundle_missing_take_fails_loudly(self):
        _v, _m, plan, _f, _fp, _s = project.prepare(self._project())
        raw = self._fake_captures(plan)
        # Drop the take for the first shot.
        raw.pop(plan["shots"][0]["shot_id"])
        captures = production._capture_record(self.root, raw)
        plan["scope"] = "REPLAY_ONLY_CAPTURE"
        styles = {shot["shot_id"]: production.shot_style(
            {"style": "clean", "grade": 0., "accent": 0.}, shot)
            for shot in plan["shots"]}
        ffmpeg, ffprobe = media.tools()
        with self.assertRaises(PlanError) as ctx:
            production._render_bundle(
                self.root, self._project(), plan, styles, captures,
                production._fingerprints(production._snapshot(
                    self._project())),
                production._engine(ffmpeg, ffprobe),
                ffmpeg, ffprobe, start=0, stop=None,
                progress=lambda s: None)
        self.assertIn("全ショットの3D撮影が必要です", str(ctx.exception))

    def test_load_parent_accepts_replay_only_manifest(self):
        _v, _m, plan, _f, _fp, _s = project.prepare(self._project())
        result, _qa = self._produce_via_bundle(plan)
        ffmpeg, ffprobe = media.tools()
        _p, _root, loaded = production._load_parent(
            result["manifest"], ffmpeg, ffprobe)
        self.assertEqual(loaded["plan"]["input_mode"], "replay_only")

    def test_revise_events_refuses_filming_parent(self):
        # Documented limitation: revise_events() refuses a parent with
        # filming, so re-planning after a manual kill edit in
        # replay-only is NOT available (the user must re-produce).
        _v, _m, plan, _f, _fp, _s = project.prepare(self._project())
        result, _qa = self._produce_via_bundle(plan)
        out = self.root / "revised.mp4"
        with self.assertRaises(PlanError) as ctx:
            production.revise_events(result["manifest"], str(out))
        self.assertIn("3D撮影あり", str(ctx.exception))


@unittest.skipUnless(REAL_FFMPEG, "ffmpeg / ffprobe が必要")
class ProduceReplayOnlyGuardTestCase(unittest.TestCase):
    """produce() early guards in replay-only (no filming work is done
    before the guard raises)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.music = self.root / "bgm.wav"
        _write_wav(self.music, 12.0)
        self.replay = self.root / "game.rofl"
        self.replay.write_bytes(b"ROFL")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps(_events_doc(), ensure_ascii=False),
            encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def _project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "replay": str(self.replay),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["Player1"],
                "input_mode": "replay_only",
                "music_start": 0,
                "beats": [0.5 * i for i in range(24)]}

    def _capture_options(self, scope):
        """A well-formed capture options dict (validate_capture_options
        requires the four keys; only the scope varies here)."""
        return {"scope": scope, "confirmed_same_replay": True,
                "confirmed_exclusive": True,
                "approved": {} if scope == "scan" else {"BLUE": ["third"]}}

    def test_produce_without_capture_fails_loudly(self):
        out = self.root / "out.mp4"
        with self.assertRaises(PlanError) as ctx:
            production.produce(self._project(), str(out), capture=None)
        self.assertIn("3D撮影が必要です", str(ctx.exception))
        self.assertFalse(out.exists())

    def test_produce_with_scan_scope_fails_loudly(self):
        out = self.root / "out.mp4"
        with self.assertRaises(PlanError) as ctx:
            production.produce(self._project(), str(out),
                               capture=self._capture_options("scan"))
        self.assertIn("first / all", str(ctx.exception))
        self.assertFalse(out.exists())

    def test_produce_with_changed_scope_fails_loudly(self):
        out = self.root / "out.mp4"
        with self.assertRaises(PlanError) as ctx:
            production.produce(self._project(), str(out),
                               capture=self._capture_options("changed"))
        self.assertIn("first / all", str(ctx.exception))
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
