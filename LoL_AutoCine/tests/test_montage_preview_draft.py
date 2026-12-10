"""Tests for the draft preview ("下書きプレビュー", preview-design.md).

New test file only. Existing tests/test_montage_*.py files are NOT
edited (test-file policy, 2026-12-09).

The draft preview has two layers:
(a) timeline + per-shot thumbnails straight from the plan (no rendering),
(b) a draft video: same shots, effects and audio mix as the full
production, drawn at 960x540 / ultrafast / CRF 28 through the existing
render path with draft=True, played in a separate ffplay window.

Covers:
* timeline_model() correctness (shot bands, beat ticks, kill marks)
  and PlanError on an invalid plan (pure logic, no FFmpeg)
* draft_key() changes when a shot, a style or an asset hash changes
* build_draft() with real FFmpeg (synthetic recording+music): the
  draft is 960x540 / 60fps / audio present / plan length / non-silent,
  qa status DRAFT
* draft vs full export: same shot count and same total length
* render_checked(draft=True) draws a 960x540 segment
* stale behaviour: a changed plan gives a new key, PreviewState
  goes stale and never plays a stale draft
* ffplay missing: find_ffplay() returns None and the fallback is the
  OS default player; play_draft() launches ffplay with -autoexit and
  the draft title
* input modes: recording_only and both render a draft; replay_only
  raises PlanError for the draft but timeline_model() still works
* PreviewState transitions (none -> building -> ready -> stale ->
  building -> ready), headless
* shot_thumbnail() extracts a 320px frame at the kill moment

What is NOT run here (needs Aimin's PC, batched later): ffplay
presence on the user's Windows FFmpeg, draft render time on the
real PC (i7-8700K), and the tkinter preview window display.

Run from this directory (the preview staging root):
    python3 tests/test_montage_preview_draft.py
    python3 -m unittest discover -s tests -v
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, production, project
from montage_studio.direction import choose_direction, shot_style
from montage_studio.planner import FPS, PlanError
from montage_studio.preview import (
    PreviewState,
    build_draft,
    discard_draft,
    draft_key,
    find_ffplay,
    open_with_default_player,
    play_draft,
    shot_thumbnail,
    timeline_model,
)
from montage_studio.production_render import (
    assemble,
    render_checked,
    verify_segment_light,
)

REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe")
                   and shutil.which("ffplay"))


def _hand_plan():
    """A small hand-built plan dict (no FFmpeg needed)."""
    def shot(sid, start, end, anchor, events):
        return {"shot_id": sid, "source_start": start * 2,
                "source_end": start * 2 + (end - start),
                "output_start": start, "output_end": end,
                "anchor_event": events[0]["id"], "anchor_output": anchor,
                "events": events,
                "camera": {"status": "PLANNED_NOT_CAPTURED"},
                "grade": 0.3}
    return {
        "schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
        "duration_frames": 360, "beat_frames": [60, 120, 180, 240, 300],
        "shots": [
            shot("shot-001", 0, 150, 60, [
                {"id": "1", "role": "kill", "match_time": 1.0,
                 "source_frame": 60, "output_frame": 60}]),
            shot("shot-002", 150, 360, 240, [
                {"id": "2", "role": "kill", "match_time": 4.0,
                 "source_frame": 270, "output_frame": 240},
                {"id": "3", "role": "assist", "match_time": 4.5,
                 "source_frame": 300, "output_frame": 270}]),
        ],
        "music_analysis": {"start_seconds": 0},
    }


def _styles_for(plan):
    style, _info = choose_direction("", "auto", model=None)
    return {s["shot_id"]: shot_style(style, s) for s in plan["shots"]}


class TimelineModelTestCase(unittest.TestCase):
    def test_bands_beats_and_marks_match_the_plan(self):
        model = timeline_model(_hand_plan())
        self.assertEqual(model["duration_frames"], 360)
        self.assertAlmostEqual(model["duration_seconds"], 6.0)
        self.assertEqual(len(model["shots"]), 2)
        first, second = model["shots"]
        self.assertEqual(first["shot_id"], "shot-001")
        self.assertEqual((first["output_start"], first["output_end"]), (0, 150))
        self.assertAlmostEqual(first["length_seconds"], 2.5)
        self.assertEqual(first["kill_count"], 1)
        self.assertAlmostEqual(first["anchor_seconds"], 1.0)
        self.assertEqual(second["kill_count"], 1)
        self.assertEqual(second["event_count"], 2)
        self.assertEqual(model["beat_seconds"], [1.0, 2.0, 3.0, 4.0, 5.0])
        marks = model["kill_marks"]
        self.assertEqual(len(marks), 3)
        self.assertEqual(marks[0]["output_seconds"], 1.0)
        self.assertEqual(marks[0]["role"], "kill")
        self.assertEqual(marks[0]["shot_id"], "shot-001")
        self.assertEqual(marks[2]["role"], "assist")
        self.assertEqual(marks[2]["output_seconds"], 4.5)

    def test_invalid_plan_fails_loudly(self):
        bad = _hand_plan()
        bad["schema"] = "WRONG"
        with self.assertRaises(PlanError):
            timeline_model(bad)
        empty = _hand_plan()
        empty["shots"] = []
        with self.assertRaises(PlanError):
            timeline_model(empty)
        broken = _hand_plan()
        broken["shots"][0]["anchor_output"] = 999
        with self.assertRaises(PlanError):
            timeline_model(broken)


class DraftKeyTestCase(unittest.TestCase):
    def test_same_inputs_give_the_same_key(self):
        plan = _hand_plan()
        styles = _styles_for(plan)
        assets = {"recording": {"sha256": "a" * 64}}
        self.assertEqual(draft_key(plan, styles, assets),
                         draft_key(plan, styles, assets))

    def test_shot_change_changes_the_key(self):
        plan = _hand_plan()
        styles = _styles_for(plan)
        assets = {"recording": {"sha256": "a" * 64}}
        before = draft_key(plan, styles, assets)
        plan["shots"][0]["output_end"] += 60
        self.assertNotEqual(before, draft_key(plan, styles, assets))

    def test_style_change_changes_the_key(self):
        plan = _hand_plan()
        styles = _styles_for(plan)
        assets = {"recording": {"sha256": "a" * 64}}
        before = draft_key(plan, styles, assets)
        styles["shot-001"] = {"style": "clean", "grade": 0., "accent": 0.}
        self.assertNotEqual(before, draft_key(plan, styles, assets))

    def test_asset_change_changes_the_key(self):
        plan = _hand_plan()
        styles = _styles_for(plan)
        before = draft_key(plan, styles, {"recording": {"sha256": "a" * 64}})
        after = draft_key(plan, styles, {"recording": {"sha256": "b" * 64}})
        self.assertNotEqual(before, after)


class PreviewStateTestCase(unittest.TestCase):
    def test_full_transition_cycle(self):
        plan = _hand_plan()
        state = PreviewState()
        self.assertEqual(state.state, "none")
        self.assertFalse(state.is_ready())
        self.assertTrue(state.needs_rebuild("k1"))
        state.set_building(plan, "k1")
        self.assertEqual(state.state, "building")
        self.assertTrue(state.matches_key("k1"))
        self.assertFalse(state.needs_rebuild("k1"))
        self.assertTrue(state.needs_rebuild("k2"))
        state.set_ready("/tmp/draft.mp4")
        self.assertTrue(state.is_ready())
        self.assertFalse(state.is_stale())
        old = state.mark_stale()
        self.assertEqual(old, "/tmp/draft.mp4")
        self.assertTrue(state.is_stale())
        self.assertFalse(state.is_ready())
        self.assertTrue(state.needs_rebuild("k1"))
        state.set_building(plan, "k2")
        state.set_ready("/tmp/draft2.mp4")
        self.assertTrue(state.is_ready())
        self.assertEqual(state.draft_path, "/tmp/draft2.mp4")

    def test_set_ready_requires_building(self):
        state = PreviewState()
        with self.assertRaises(PlanError):
            state.set_ready("/tmp/draft.mp4")

    def test_mark_stale_without_draft_is_harmless(self):
        state = PreviewState()
        self.assertIsNone(state.mark_stale())
        self.assertEqual(state.state, "none")

    def test_clear_resets_and_returns_old_path(self):
        state = PreviewState()
        state.set_building(_hand_plan(), "k1")
        state.set_ready("/tmp/draft.mp4")
        self.assertEqual(state.clear(), "/tmp/draft.mp4")
        self.assertEqual(state.state, "none")
        self.assertIsNone(state.draft_path)


class FfplayTestCase(unittest.TestCase):
    def test_find_ffplay_returns_none_when_missing(self):
        with patch("montage_studio.preview.shutil.which",
                   return_value=None):
            self.assertIsNone(find_ffplay())

    def test_find_ffplay_returns_found_path(self):
        with patch("montage_studio.preview.shutil.which",
                   return_value="/usr/bin/ffplay"):
            self.assertEqual(find_ffplay(), "/usr/bin/ffplay")

    def test_play_draft_missing_file_fails_loudly(self):
        with self.assertRaises(media.MediaError):
            play_draft("/tmp/does-not-exist-draft.mp4", "/usr/bin/ffplay")

    def test_play_draft_launches_ffplay_with_draft_flags(self):
        draft = Path(tempfile.mkdtemp()) / "draft.mp4"
        draft.write_bytes(b"fake")
        try:
            seen = {}

            class FakeProc:
                pass

            def fake_popen(args, **kwargs):
                seen["args"] = list(args)
                return FakeProc()

            with patch("montage_studio.preview.subprocess.Popen",
                       side_effect=fake_popen):
                proc = play_draft(str(draft), "/usr/bin/ffplay", start=2.5)
            self.assertIsInstance(proc, FakeProc)
            args = seen["args"]
            self.assertEqual(args[0], "/usr/bin/ffplay")
            self.assertIn("-autoexit", args)
            self.assertIn("AutoCine プレビュー（下書き）", args)
            self.assertIn("-ss", args)
            self.assertEqual(args[args.index("-ss") + 1], "2.500")
            self.assertEqual(args[-1], str(draft))
        finally:
            shutil.rmtree(draft.parent, ignore_errors=True)

    def test_open_with_default_player_returns_path(self):
        # On this Linux VM there is no OS player launch: the path is
        # returned so the caller can show it.
        draft = Path(tempfile.mkdtemp()) / "draft.mp4"
        draft.write_bytes(b"fake")
        try:
            self.assertEqual(open_with_default_player(str(draft)), str(draft))
        finally:
            shutil.rmtree(draft.parent, ignore_errors=True)


def _mean_volume(path, ffmpeg="ffmpeg"):
    """Mean volume (dB) of an audio file via volumedetect."""
    out = subprocess.run(
        [ffmpeg, "-hide_banner", "-v", "info", "-nostdin",
         "-i", str(path), "-vn", "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True, check=True)
    import re
    found = re.findall(r"mean_volume:\s*(-?(?:\d+(?:\.\d+)?|inf)) dB",
                       out.stderr)
    return float(found[-1]) if found else None


# ----------------------------------------------------------------------
# Real-FFmpeg tests (synthetic recording + music, no real ROFL)
# ----------------------------------------------------------------------

@unittest.skipUnless(REAL_FFMPEG,
                     "draft preview needs real ffmpeg / ffprobe / ffplay")
class DraftRenderRealTestCase(unittest.TestCase):
    """build_draft() end-to-end with synthetic media."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ac-preview-")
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
        cls.events_json = cls.root / "events.json"
        cls.events_json.write_text(json.dumps(
            {"events": [
                {"event_id": 1, "time": 5.0, "killer": "PlayerA",
                 "victim": "Enemy1", "assisters": []},
                {"event_id": 2, "time": 8.0, "killer": "PlayerA",
                 "victim": "Enemy2", "assisters": []}]},
            ensure_ascii=False), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _recording_only_project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(self.manual),
                "music_start": 0,
                "beats": [0.5 * i for i in range(24)]}

    def _both_project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["PlayerA"],
                "sync": {"match0": 0, "video0": 0, "match1": 12,
                         "video1": 12},
                "music_start": 0,
                "beats": [0.5 * i for i in range(24)]}

    def _plan_and_styles(self, proj):
        _v, _m, plan, _f, _fp, _s = project.prepare(
            proj, progress=lambda s: None)
        return plan, _styles_for(plan)

    def _probe_video(self, path):
        info = media.probe(Path(path), self.ffprobe)
        return media.stream(info, "video"), media.stream(info, "audio"), info

    def test_build_draft_makes_540p_60fps_draft_with_audio(self):
        plan, styles = self._plan_and_styles(self._recording_only_project())
        self.assertGreaterEqual(len(plan["shots"]), 1)
        result = build_draft(self._recording_only_project(), plan, styles,
                             progress=lambda s: None)
        try:
            draft = Path(result["draft_path"])
            self.assertTrue(draft.is_file())
            self.assertEqual(draft.name, "draft.mp4")
            self.assertEqual(result["qa"]["status"], "DRAFT")
            video, audio, info = self._probe_video(draft)
            self.assertEqual((video["width"], video["height"]), (960, 540))
            self.assertEqual(video["codec_name"], "h264")
            self.assertAlmostEqual(float(Fraction(video["avg_frame_rate"])),
                                   60.0, delta=0.1)
            self.assertEqual(audio["codec_name"], "aac")
            self.assertAlmostEqual(
                media.duration(info, "video"),
                plan["duration_frames"] / FPS, delta=0.2)
            mean = _mean_volume(draft, self.ffmpeg)
            self.assertIsNotNone(mean)
            self.assertGreater(mean, -55)
        finally:
            discard_draft(result["root"])

    def test_draft_segment_is_960x540(self):
        plan, styles = self._plan_and_styles(self._recording_only_project())
        shot = plan["shots"][0]
        root = self.root / "seg"
        root.mkdir(exist_ok=True)
        row = render_checked(str(self.recording), shot, root,
                             "segment-0000.mov", self.ffmpeg, self.ffprobe,
                             styles[shot["shot_id"]], draft=True)
        self.assertEqual(row["qa"]["frames"],
                         shot["output_end"] - shot["output_start"])
        info = media.probe(root / "segment-0000.mov", self.ffprobe,
                           count=True)
        video = media.stream(info, "video")
        self.assertEqual((video["width"], video["height"]), (960, 540))
        self.assertEqual(int(video["nb_read_frames"]),
                         shot["output_end"] - shot["output_start"])

    def test_draft_matches_full_export_length(self):
        plan, styles = self._plan_and_styles(self._recording_only_project())
        proj = self._recording_only_project()
        draft = build_draft(proj, plan, styles, progress=lambda s: None)
        try:
            full_root = self.root / "full"
            full_root.mkdir(exist_ok=True)
            names = []
            for i, shot in enumerate(plan["shots"]):
                name = f"segment-{i:04d}.mov"
                render_checked(str(self.recording), shot, full_root, name,
                               self.ffmpeg, self.ffprobe,
                               styles[shot["shot_id"]])
                names.append(name)
            candidate, qa = assemble(full_root, names, str(self.music),
                                     plan, 0, self.ffmpeg, self.ffprobe,
                                     lambda s: None)
            self.assertEqual(qa["status"], "PASS_OBJECTIVE_MEDIA_QA")
            _v, _a, draft_info = self._probe_video(draft["draft_path"])
            _v, _a, full_info = self._probe_video(candidate)
            self.assertAlmostEqual(
                media.duration(draft_info, "video"),
                media.duration(full_info, "video"), delta=0.2)
            self.assertAlmostEqual(
                media.duration(draft_info, "video"),
                plan["duration_frames"] / FPS, delta=0.2)
        finally:
            discard_draft(draft["root"])
            shutil.rmtree(full_root, ignore_errors=True)

    def test_build_draft_without_recording_fails_loudly(self):
        plan, styles = self._plan_and_styles(self._recording_only_project())
        proj = self._recording_only_project()
        proj.pop("recording")
        with self.assertRaises(PlanError) as ctx:
            build_draft(proj, plan, styles)
        self.assertIn("録画が必要です", str(ctx.exception))

    def test_build_draft_in_both_mode_works(self):
        plan, styles = self._plan_and_styles(self._both_project())
        result = build_draft(self._both_project(), plan, styles,
                             progress=lambda s: None)
        try:
            self.assertTrue(Path(result["draft_path"]).is_file())
            self.assertEqual(result["qa"]["status"], "DRAFT")
        finally:
            discard_draft(result["root"])

    def test_thumbnail_extracts_kill_frame(self):
        plan, _styles = self._plan_and_styles(self._recording_only_project())
        shot = plan["shots"][0]
        dst = self.root / "thumb.png"
        out = shot_thumbnail(str(self.recording), shot, dst, self.ffmpeg)
        self.assertTrue(Path(out).is_file())
        info = media.probe(dst, self.ffprobe)
        video = media.stream(info, "video")
        self.assertEqual(video["width"], 320)
        with self.assertRaises(PlanError):
            shot_thumbnail(None, shot, self.root / "none.png", self.ffmpeg)

    def test_failed_draft_leaves_no_partial_file(self):
        plan, styles = self._plan_and_styles(self._recording_only_project())
        proj = self._recording_only_project()
        proj["music"] = str(self.root / "missing-bgm.wav")
        before = {p for p in Path(tempfile.gettempdir()).glob(
            "autocine-preview-*") if p.is_dir()}
        with self.assertRaises((PlanError, media.MediaError)):
            build_draft(proj, plan, styles, progress=lambda s: None)
        after = {p for p in Path(tempfile.gettempdir()).glob(
            "autocine-preview-*") if p.is_dir()}
        self.assertEqual(after, before)


@unittest.skipUnless(REAL_FFMPEG,
                     "draft preview needs real ffmpeg / ffprobe / ffplay")
class ReplayOnlyPreviewRealTestCase(unittest.TestCase):
    """Replay-only: timeline works, the draft video is refused (v1)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ac-preview-ro-")
        self.root = Path(self._tmp.name)
        self.ffmpeg, self.ffprobe = media.tools()
        self.music = self.root / "bgm.wav"
        media.call([self.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:sample_rate=48000:duration=12",
                    str(self.music)])
        self.replay = self.root / "game.rofl"
        self.replay.write_bytes(b"ROFL")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(json.dumps(
            {"length": 12, "events": [
                {"event_id": 1, "time": 5.0, "killer": "Player1",
                 "victim": "Enemy1", "assisters": []},
                {"event_id": 2, "time": 8.0, "killer": "Player1",
                 "victim": "Enemy2", "assisters": []}]},
            ensure_ascii=False), encoding="utf-8")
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

    def test_timeline_works_without_recording(self):
        _v, _m, plan, _f, _fp, _s = project.prepare(
            self._project(), progress=lambda s: None)
        model = timeline_model(plan)
        self.assertGreaterEqual(len(model["shots"]), 1)
        self.assertGreater(len(model["kill_marks"]), 0)

    def test_draft_video_needs_filming(self):
        _v, _m, plan, _f, _fp, _s = project.prepare(
            self._project(), progress=lambda s: None)
        styles = _styles_for(plan)
        with self.assertRaises(PlanError) as ctx:
            build_draft(self._project(), plan, styles,
                        progress=lambda s: None)
        self.assertIn("3D撮影が必要です", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
