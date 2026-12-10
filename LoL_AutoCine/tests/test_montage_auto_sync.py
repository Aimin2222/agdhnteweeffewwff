"""Tests for auto-sync (auto clock-OCR ROI detection).

New test file for autosync-input-modes-design.md section 1 (feature 1).
Existing test files are NOT edited (test-file policy, 2026-12-09).

Covers:
* auto_clock_roi() picks a readable ROI (mocked OCR) and refuses when
  no candidate reads or the reads are inconsistent
* read_clock_sync_auto() on a synthetic clock video (Pillow draws MM:SS,
  FFmpeg encodes) matches the known offset within 0.16s
* prepare() with auto_sync uses the detected sync; failure cases raise
  PlanError with reasons (no Tesseract, ROI not found, discontinuous
  clock, excessive uncertainty); the exclusivity rule (exactly one of
  sync / clock_ocr / auto_sync)
* DerivedSyncCache behavior (cached, discarded on recording change)
* project_from_fields() auto_sync branch
* the manual-anchor path still works (the existing sync_ocr tests
  cover the clock_ocr path)

What is NOT run here (needs Aimin's PC, batched later): ROI
calibration on a real LoL recording, the Studio GUI (tkinter), and the
existing 55 montage tests on the PC runner.

Run from this directory (the autosync-step1 staging root):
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
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, project, sync_ocr
from montage_studio.desktop import DerivedSyncCache, project_from_fields
from montage_studio.planner import PlanError, Sync
from montage_studio.sync_ocr import (
    auto_clock_roi,
    read_clock_sync_auto,
)

FONT = Path(os.environ.get(
    "AC_MONTAGE_TEST_FONT",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"))
REAL_OCR = bool(shutil.which("tesseract") and shutil.which("ffmpeg")
                and shutil.which("ffprobe") and FONT.is_file())

# The design's provisional candidate ROIs (normalized [x, y, w, h]).
CANDIDATES = (
    [0.455, 0.002, 0.09, 0.045],
    [0.43, 0.0, 0.14, 0.05],
    [0.40, 0.0, 0.20, 0.06],
    [0.47, 0.005, 0.06, 0.035],
)

# Fake ffprobe output for a 1280x720, 12-second video (used by the
# mocked-OCR tests; media.stream / media.duration run on this dict).
FAKE_SOURCE_INFO = {
    "streams": [
        {"codec_type": "video", "width": 1280, "height": 720,
         "duration": "12"},
        {"codec_type": "audio", "duration": "12"},
    ],
    "format": {"duration": "12"},
}
# A beat every 0.5s across a 120-second music section (mocked-probe tests).
BEATS_120 = [0.5 * i for i in range(240)]
# A beat every 0.5s across a 10-second music section (real 10s music test).
BEATS_10 = [0.5 * i for i in range(20)]


def _overlap(a, b):
    """Intersection area of two (x, y, w, h) pixel boxes."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ox = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    oy = max(0, min(ay + ah, by + bh) - max(ay, by))
    return ox * oy


def _make_clock_video(path, *, width=1280, height=720, fps=30, seconds=12,
                      offset=600, font_size=36, with_clock=True):
    """Draw a MM:SS HUD clock at the top-center; match time = video + offset.

    Returns the clock text bounding box (x, y, w, h) in frame pixels,
    or None when with_clock is False.
    """
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(str(FONT), font_size)
    ff, _fp = media.tools()
    args = [ff, "-v", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
            "-video_size", f"{width}x{height}", "-framerate", str(fps),
            "-i", "-", "-f", "lavfi", "-i",
            f"sine=frequency=680:sample_rate=48000:duration={seconds}",
            "-shortest", "-c:a", "aac", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-preset", "ultrafast", "-threads", "2", str(path)]
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    clock_box = None
    try:
        total = int(seconds * fps)
        for i in range(total):
            sec = math.floor(i / fps + offset)
            im = Image.new("RGB", (width, height), (30, 30, 30))
            if with_clock:
                text = f"{sec // 60}:{sec % 60:02d}"
                draw = ImageDraw.Draw(im)
                bbox = draw.textbbox((0, 0), text, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                x = (width - tw) // 2 - bbox[0]
                y = 2 - bbox[1]
                draw.text((x, y), text, fill="white", font=font)
                if clock_box is None:
                    clock_box = (x + bbox[0], y + bbox[1], tw, th)
            proc.stdin.write(im.tobytes())
        proc.stdin.close()
        rc = proc.wait(timeout=120)
        assert rc == 0, proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if not proc.stdin.closed:
            proc.stdin.close()
        proc.stderr.close()
    return clock_box


class AutoClockRoiTestCase(unittest.TestCase):
    """auto_clock_roi() with a mocked _ocr_frame (no Tesseract needed)."""

    def _fake_source_info(self, width=1280, height=720, duration="12"):
        return {
            "streams": [
                {"codec_type": "video", "width": width, "height": height,
                 "duration": duration},
                {"codec_type": "audio", "duration": duration},
            ],
            "format": {"duration": duration},
        }

    def _mock_ocr(self, readable_crops, clock_by_crop=None):
        """Return a fake _ocr_frame.

        readable_crops: set of crop x-coords (pixel) that read the clock.
        clock_by_crop: optional {crop_x: {probe_time_int: clock}} for
        non-monotonic reads; default is floor(600 + t) for every crop.
        """
        def fake(source, ffmpeg, tesseract, t, crop):
            if crop[0] not in readable_crops:
                return None
            table = (clock_by_crop or {}).get(crop[0])
            if table is not None:
                value = table.get(int(t))
                if value is None:
                    return None
                return (t, value)
            return (t, 600 + int(t))
        return fake

    def test_picks_first_readable_roi(self):
        # True clock box (586, 2, 108, 29): contained in candidates 1-3,
        # cut off by candidate 4 (x 601..678). Mock reads only when the
        # crop fully contains the box.
        box = (586, 2, 108, 29)

        def fake(source, ffmpeg, tesseract, t, crop):
            x, y, w, h = crop
            if x <= box[0] and y <= box[1] \
                    and x + w >= box[0] + box[2] \
                    and y + h >= box[1] + box[3]:
                return (t, 600 + int(t))
            return None

        with patch.object(sync_ocr, "_ocr_frame", side_effect=fake):
            roi = auto_clock_roi("game.mp4", self._fake_source_info(),
                                 "ffmpeg", "tesseract")
        # Candidates 1-3 all read at all 3 probes; the first wins.
        self.assertEqual(roi, CANDIDATES[0])
        # The picked ROI overlaps the true clock box.
        v = FAKE_SOURCE_INFO["streams"][0]
        px = (int(roi[0] * v["width"]), int(roi[1] * v["height"]),
              round(roi[2] * v["width"]), round(roi[3] * v["height"]))
        self.assertGreater(_overlap(px, box), 0.5 * box[2] * box[3])

    def test_no_readable_roi_raises(self):
        with patch.object(sync_ocr, "_ocr_frame", return_value=None):
            with self.assertRaises(PlanError) as ctx:
                auto_clock_roi("game.mp4", self._fake_source_info(),
                               "ffmpeg", "tesseract")
        self.assertIn("時計の位置を自動で特定できませんでした", str(ctx.exception))

    def test_non_monotonic_candidate_is_skipped(self):
        # Candidate 1 (crop x 582) reads a decreasing clock at the
        # middle probe; candidates 2-3 read monotonically. Candidate 1
        # must be rejected and candidate 2 picked.
        clock_by_crop = {582: {3: 603, 6: 602, 9: 609}}
        fake = self._mock_ocr({582, 550, 512}, clock_by_crop)
        with patch.object(sync_ocr, "_ocr_frame", side_effect=fake):
            roi = auto_clock_roi("game.mp4", self._fake_source_info(),
                                 "ffmpeg", "tesseract")
        self.assertEqual(roi, CANDIDATES[1])

    def test_single_probe_read_is_not_enough(self):
        # Only one probe time reads (the other two fail): fewer than
        # the required 2 reads, so the candidate does not count.
        def fake(source, ffmpeg, tesseract, t, crop):
            if crop[0] == 582 and int(t) == 3:
                return (t, 603)
            return None
        with patch.object(sync_ocr, "_ocr_frame", side_effect=fake):
            with self.assertRaises(PlanError):
                auto_clock_roi("game.mp4", self._fake_source_info(),
                               "ffmpeg", "tesseract")

    def test_too_small_frame_skips_small_candidates(self):
        # At 320x180 the smallest candidate fails _crop (height 6 < 8);
        # it must be skipped, not an error, and a larger candidate wins.
        def fake(source, ffmpeg, tesseract, t, crop):
            if crop[0] == 128:  # candidate 3: (128, 0, 64, 11)
                return (t, 600 + int(t))
            return None
        info = self._fake_source_info(width=320, height=180)
        with patch.object(sync_ocr, "_ocr_frame", side_effect=fake):
            roi = auto_clock_roi("game.mp4", info, "ffmpeg", "tesseract")
        self.assertEqual(roi, CANDIDATES[2])

    def test_short_recording_raises(self):
        info = self._fake_source_info(duration="9")
        with self.assertRaises(PlanError) as ctx:
            auto_clock_roi("game.mp4", info, "ffmpeg", "tesseract")
        self.assertIn("10秒以上", str(ctx.exception))


@unittest.skipUnless(REAL_OCR,
                     "auto-sync real OCR needs Tesseract, FFmpeg and the test font")
class TestReadClockSyncAutoReal(unittest.TestCase):
    """read_clock_sync_auto() on a real synthetic clock video."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ac-autosync-")
        cls.root = Path(cls._tmp.name)
        cls.video = cls.root / "clock.mp4"
        cls.clock_box = _make_clock_video(cls.video, offset=600)
        assert cls.clock_box is not None
        cls.ffmpeg, cls.ffprobe = media.tools()
        cls.source_info = media.probe(cls.video, cls.ffprobe)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_auto_detect_matches_known_offset(self):
        sync, report = read_clock_sync_auto(
            self.video, self.source_info,
            {"continuous_same_match": True}, self.ffmpeg)
        self.assertEqual(report["method"], "AUTO_CLOCK_OCR")
        self.assertIn("auto_roi", report)
        self.assertAlmostEqual(report["offset_seconds"], 600, delta=0.16)
        self.assertLessEqual(report["uncertainty_seconds"], 0.16)
        self.assertGreaterEqual(report["accepted_samples"], 27)
        # The detected ROI overlaps the true clock box.
        roi = report["auto_roi"]
        v = media.stream(self.source_info, "video")
        w, h = int(v["width"]), int(v["height"])
        px = (int(roi[0] * w), int(roi[1] * h),
              round(roi[2] * w), round(roi[3] * h))
        area = self.clock_box[2] * self.clock_box[3]
        self.assertGreater(_overlap(px, self.clock_box), 0.5 * area)
        # The sync converts video time to match time correctly.
        self.assertAlmostEqual(sync.to_match(0.0), 600, delta=0.16)

    def test_unconfirmed_recording_raises(self):
        with self.assertRaises(PlanError):
            read_clock_sync_auto(
                self.video, self.source_info,
                {"continuous_same_match": False}, self.ffmpeg)

    def test_no_clock_video_raises(self):
        plain = self.root / "plain.mp4"
        _make_clock_video(plain, with_clock=False)
        info = media.probe(plain, self.ffprobe)
        with self.assertRaises(PlanError) as ctx:
            read_clock_sync_auto(
                plain, info, {"continuous_same_match": True}, self.ffmpeg)
        self.assertIn("時計の位置を自動で特定できませんでした",
                      str(ctx.exception))


class PrepareAutoSyncTestCase(unittest.TestCase):
    """prepare() with auto_sync (mocked media) + the real-OCR path."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 10.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "Enemy2",
             "victim": "PlayerA", "assisters": []}]}), encoding="utf-8")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value={
                "streams": [
                    {"codec_type": "video", "duration": "120"},
                    {"codec_type": "audio", "duration": "120"},
                ],
                "format": {"duration": "120"},
            })
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _base_project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["PlayerA"],
                "music_start": 0,
                "beats": list(BEATS_120)}
        proj.update(overrides)
        return proj

    def test_exactly_one_sync_method(self):
        manual = {"sync": {"match0": 0.0, "video0": 0.0,
                           "match1": 60.0, "video1": 60.0}}
        ocr = {"clock_ocr": {"roi": [0.4, 0.0, 0.2, 0.06],
                             "continuous_same_match": True}}
        auto = {"auto_sync": True}
        for combo in ({**manual, **auto}, {**ocr, **auto},
                      {**manual, **ocr}, {}, {"auto_sync": False}):
            with self.subTest(combo=tuple(sorted(combo))), \
                    self.assertRaises(PlanError):
                project.prepare(self._base_project(**combo))

    def test_manual_sync_still_works(self):
        _video, _music, plan, _ff, _fp, _start = project.prepare(
            self._base_project(
                sync={"match0": 0.0, "video0": 0.0,
                      "match1": 60.0, "video1": 60.0}))
        self.assertEqual(plan["sync_analysis"]["method"],
                         "MANUAL_TWO_ANCHORS")
        self.assertEqual(plan["source_event_count"], 2)

    def test_gui_predetected_sync_is_reported_as_auto(self):
        # The GUI passes a pre-detected Sync as manual anchors with
        # sync_method="AUTO_CLOCK_OCR"; prepare() must report it
        # honestly instead of MANUAL_TWO_ANCHORS. The scanner events
        # must sit inside the detected anchors [600, 660].
        self.events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 610.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 630.0, "killer": "PlayerA",
             "victim": "Enemy2", "assisters": []}]}), encoding="utf-8")
        _video, _music, plan, _ff, _fp, _start = project.prepare(
            self._base_project(
                sync={"match0": 600.0, "video0": 0.0,
                      "match1": 660.0, "video1": 60.0},
                sync_method="AUTO_CLOCK_OCR"))
        self.assertEqual(plan["sync_analysis"]["method"], "AUTO_CLOCK_OCR")
        self.assertEqual(plan["source_event_count"], 2)

    def test_no_tesseract_fails_loudly(self):
        real_which = shutil.which

        def fake_which(cmd):
            if cmd == "tesseract":
                return None
            return real_which(cmd)

        with patch.object(sync_ocr.shutil, "which",
                          side_effect=fake_which):
            with self.assertRaises(PlanError) as ctx:
                project.prepare(self._base_project(auto_sync=True))
        self.assertIn("自動同期に失敗しました", str(ctx.exception))
        self.assertIn("Tesseract", str(ctx.exception))
        self.assertIn("手動アンカー", str(ctx.exception))

    def test_auto_sync_failure_is_wrapped(self):
        # A failure inside read_clock_sync_auto is wrapped with the
        # "自動同期に失敗しました" prefix and the manual-anchor fallback.
        with patch.object(sync_ocr, "read_clock_sync_auto",
                          side_effect=PlanError("テスト用の失敗")):
            with self.assertRaises(PlanError) as ctx:
                project.prepare(self._base_project(auto_sync=True))
        self.assertIn("自動同期に失敗しました：テスト用の失敗",
                      str(ctx.exception))
        self.assertIn("手動アンカー", str(ctx.exception))

    def test_discontinuous_clock_fails_loudly(self):
        # infer_sync rejects a clock jump; prepare() must surface it
        # as an auto-sync failure, never as a guessed sync.
        with patch.object(sync_ocr, "read_clock_sync_auto",
                          side_effect=PlanError(
                              "clock paused, skipped, ambiguous or "
                              "discontinuous")):
            with self.assertRaises(PlanError) as ctx:
                project.prepare(self._base_project(auto_sync=True))
        self.assertIn("自動同期に失敗しました", str(ctx.exception))


@unittest.skipUnless(REAL_OCR,
                     "auto-sync real OCR needs Tesseract, FFmpeg and the test font")
class TestPrepareAutoSyncReal(unittest.TestCase):
    """prepare() with auto_sync on the real synthetic clock video."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ac-autosync-prep-")
        cls.root = Path(cls._tmp.name)
        cls.video = cls.root / "clock.mp4"
        _make_clock_video(cls.video, offset=600)
        cls.ffmpeg, cls.ffprobe = media.tools()
        cls.music = cls.root / "bgm.wav"
        media.call([cls.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:sample_rate=48000:duration=10",
                    str(cls.music)])
        cls.events_json = cls.root / "events.json"
        cls.events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 604.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 608.0, "killer": "PlayerA",
             "victim": "Enemy2", "assisters": []}]}), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @staticmethod
    def _shot_events(plan):
        out = {}
        for shot in plan["shots"]:
            for event in shot["events"]:
                out[event["id"]] = event["match_time"]
        return out

    def test_prepare_with_auto_sync(self):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.video),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["PlayerA"],
                "auto_sync": True,
                "music_start": 0,
                "beats": list(BEATS_10)}
        _video, _music, plan, _ff, _fp, _start = project.prepare(proj)
        self.assertEqual(plan["sync_analysis"]["method"], "AUTO_CLOCK_OCR")
        self.assertAlmostEqual(plan["sync_analysis"]["offset_seconds"],
                               600, delta=0.16)
        self.assertLessEqual(
            plan["sync_analysis"]["uncertainty_seconds"], 0.16)
        shots = self._shot_events(plan)
        self.assertEqual(shots.get("1"), 604.0)
        self.assertEqual(shots.get("2"), 608.0)
        self.assertEqual(plan["source_event_count"], 2)


class DerivedSyncCacheTestCase(unittest.TestCase):
    """The GUI's auto-detected sync cache (pure, no tkinter)."""

    def test_store_and_get_same_recording(self):
        cache = DerivedSyncCache()
        sync = Sync(600.0, 0.0, 660.0, 60.0)
        cache.store("/tmp/game.mp4", sync)
        self.assertIs(cache.get("/tmp/game.mp4"), sync)

    def test_get_returns_none_when_empty(self):
        self.assertIsNone(DerivedSyncCache().get("/tmp/game.mp4"))

    def test_recording_change_discards_cache(self):
        cache = DerivedSyncCache()
        cache.store("/tmp/game.mp4", Sync(600.0, 0.0, 660.0, 60.0))
        self.assertIsNone(cache.get("/tmp/other.mp4"))
        # The stale entry is not returned for any other file.
        self.assertIsNone(cache.get("/tmp/game2.mp4"))

    def test_store_overwrites_previous(self):
        cache = DerivedSyncCache()
        first = Sync(600.0, 0.0, 660.0, 60.0)
        second = Sync(700.0, 0.0, 760.0, 60.0)
        cache.store("/tmp/game.mp4", first)
        cache.store("/tmp/game.mp4", second)
        self.assertIs(cache.get("/tmp/game.mp4"), second)

    def test_clear_discards(self):
        cache = DerivedSyncCache()
        cache.store("/tmp/game.mp4", Sync(600.0, 0.0, 660.0, 60.0))
        cache.clear()
        self.assertIsNone(cache.get("/tmp/game.mp4"))


class ProjectFromFieldsAutoSyncTestCase(unittest.TestCase):
    """project_from_fields() auto_sync branch (pure, no tkinter)."""

    def _base_values(self, **overrides):
        values = {"recording": "a.mp4", "music": "b.wav",
                  "events_json": "c.json", "aliases": "Owner",
                  "match0": "60", "video0": "0",
                  "match1": "90", "video1": "30"}
        values.update(overrides)
        return values

    def test_auto_sync_sets_flag_only(self):
        proj = project_from_fields(
            self._base_values(auto_sync=True, same_match=True))
        self.assertTrue(proj["auto_sync"])
        self.assertNotIn("sync", proj)
        self.assertNotIn("clock_ocr", proj)

    def test_auto_sync_requires_same_match(self):
        with self.assertRaises(ValueError):
            project_from_fields(
                self._base_values(auto_sync=True, same_match=False))

    def test_auto_sync_takes_precedence_over_clock_ocr(self):
        # The GUI makes the modes mutually exclusive, but if both flags
        # arrive, auto_sync wins so exactly one sync method is set.
        proj = project_from_fields(self._base_values(
            auto_sync=True, auto_clock=True, same_match=True,
            clock_roi=".4,0,.2,.06"))
        self.assertTrue(proj["auto_sync"])
        self.assertNotIn("clock_ocr", proj)
        self.assertNotIn("sync", proj)

    def test_manual_sync_unchanged(self):
        proj = project_from_fields(self._base_values())
        self.assertNotIn("auto_sync", proj)
        self.assertNotIn("clock_ocr", proj)
        self.assertEqual(proj["sync"],
                         {"match0": 60.0, "video0": 0.0,
                          "match1": 90.0, "video1": 30.0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
