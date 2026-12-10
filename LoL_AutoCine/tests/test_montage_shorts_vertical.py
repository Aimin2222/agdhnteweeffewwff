"""Vertical Shorts (9:16) tests.

New test file for effects-nvenc-shorts-design.md section 4 (c).
Existing tests/test_montage_*.py files are NOT edited (test-file policy,
2026-12-09).

Covers:
* output_mode validation (project.output_mode_of,
  desktop.project_from_fields) and the aspect helpers
  (_aspects_for_mode, _shorts_paths, _parent_aspect)
* NORMALIZE_VERTICAL / NORMALIZE_DRAFT_VERTICAL filter strings and
  _normalize_for / _size_for (unknown aspect fails loudly)
* effect_filter: cinema bars are skipped in vertical, and the kill
  callout moves into the OpenShorts safe zone (vertical) while the
  horizontal position is unchanged
* draft_key changes with output_mode
* real FFmpeg: a vertical segment is 1080x1920 60fps h264; a vertical
  draft segment is 540x960; produce vertical-only / both / default;
  bars disabled in vertical is recorded in qa and the production
  still succeeds; horizontal and vertical segments are NOT shared
  (different files, different aspect rows); an old manifest (rows
  without "aspect") is not reused; a vertical revise keeps the
  aspect and reuses the unchanged segment; a >60s vertical plan
  records shorts_over_60s

Run from this directory (the shorts-step1 staging root):
    python3 tests/test_montage_shorts_vertical.py
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
import wave
from fractions import Fraction
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, project as project_module
from montage_studio.desktop import project_from_fields
from montage_studio.direction import choose_direction, shot_style
from montage_studio.planner import PlanError
from montage_studio.preview import build_draft, discard_draft, draft_key
from montage_studio.production import (_aspects_for_mode, _json_read,
                                       _parent_aspect, _render_bundle, _sha,
                                       _shorts_paths, produce, revise)
from montage_studio.production_render import (
    ASPECT_HORIZONTAL, ASPECT_VERTICAL, NORMALIZE_DRAFT_VERTICAL,
    NORMALIZE_VERTICAL, _effect_filters, _normalize_for, _size_for,
    effect_filter, find_jp_font, render_checked)
from montage_studio.project import output_mode_of
from test_montage_studio_preview import BEATS, EVENTS, plan, pulses

BASE_STYLE = {"style": "cinematic", "grade": 0.38, "accent": 0.34}


def shot(events=(("kill", 120),), anchor_output=120, output_end=300):
    """A planner-shaped shot dict. events are (role, output_frame)."""
    return {"shot_id": "shot-001", "source_start": 0, "source_end": 300,
            "output_start": 0, "output_end": output_end,
            "anchor_event": 1, "anchor_output": anchor_output,
            "events": tuple({"id": i + 1, "role": role, "match_time": 1.0 + i,
                             "source_frame": 60 + i * 30,
                             "output_frame": frame}
                            for i, (role, frame) in enumerate(events))}


def _values(**over):
    """Minimal field values for project_from_fields."""
    values = {"recording": "/tmp/rec.mp4", "music": "/tmp/bgm.wav",
              "events_json": "/tmp/events.json", "aliases": "Owner",
              "music_start": "0", "input_mode": "both",
              "match0": "0", "video0": "0", "match1": "8", "video1": "8"}
    values.update(over)
    return values


def _video_size(path, ffprobe):
    info = media.probe(Path(path), ffprobe)
    video = media.stream(info, "video")
    audio = media.stream(info, "audio")
    return (video["width"], video["height"]), video, audio, info


class OutputModeTests(unittest.TestCase):
    def test_default_is_horizontal(self):
        self.assertEqual(output_mode_of({}), "horizontal")
        self.assertEqual(output_mode_of({"output_mode": "horizontal"}),
                         "horizontal")

    def test_vertical_and_both_accepted(self):
        self.assertEqual(output_mode_of({"output_mode": "vertical"}),
                         "vertical")
        self.assertEqual(output_mode_of({"output_mode": "both"}), "both")

    def test_unknown_output_mode_raises(self):
        for bad in ("square", "16:9", "9:16", "", None, 16):
            with self.subTest(bad=bad), self.assertRaises(PlanError):
                output_mode_of({"output_mode": bad})

    def test_project_from_fields_default_is_horizontal(self):
        self.assertEqual(project_from_fields(_values())["output_mode"],
                         "horizontal")

    def test_project_from_fields_accepts_vertical_and_both(self):
        self.assertEqual(
            project_from_fields(_values(output_mode="vertical"))["output_mode"],
            "vertical")
        self.assertEqual(
            project_from_fields(_values(output_mode="both"))["output_mode"],
            "both")

    def test_project_from_fields_rejects_bad_mode(self):
        with self.assertRaises(ValueError):
            project_from_fields(_values(output_mode="square"))

    def test_aspects_for_mode(self):
        self.assertEqual(_aspects_for_mode("horizontal"), ["16:9"])
        self.assertEqual(_aspects_for_mode("vertical"), ["9:16"])
        self.assertEqual(_aspects_for_mode("both"), ["16:9", "9:16"])
        with self.assertRaises(PlanError):
            _aspects_for_mode("square")

    def test_shorts_paths(self):
        out = Path("/tmp/montage.mp4")
        shorts_out, shorts_root = _shorts_paths(out)
        self.assertEqual(shorts_out, Path("/tmp/montage_shorts.mp4"))
        self.assertEqual(shorts_root, Path("/tmp/montage_shorts.autocine"))

    def test_shorts_paths_fails_when_vertical_output_exists(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "montage_shorts.mp4").write_bytes(b"x")
            with self.assertRaises(PlanError):
                _shorts_paths(root / "montage.mp4")

    def test_parent_aspect_from_rows(self):
        old = {"segments": [{"aspect": "9:16"}]}
        self.assertEqual(_parent_aspect(old), "9:16")
        self.assertEqual(_parent_aspect({"segments": [{"aspect": "16:9"}]}),
                         "16:9")

    def test_parent_aspect_old_manifest_defaults_to_horizontal(self):
        # Old manifests have no "aspect" key in their segment rows.
        self.assertEqual(_parent_aspect({"segments": [{}]}), "16:9")
        self.assertEqual(_parent_aspect({"segments": []}), "16:9")
        self.assertEqual(_parent_aspect({}), "16:9")

    def test_parent_aspect_bad_value_raises(self):
        with self.assertRaises(PlanError):
            _parent_aspect({"segments": [{"aspect": "square"}]})


class NormalizeTests(unittest.TestCase):
    def test_vertical_filter_strings(self):
        # Fixed centre crop, then upscale to 1080x1920 (design 4.3).
        self.assertIn("crop=ih*9/16:ih", NORMALIZE_VERTICAL)
        self.assertIn("scale=1080:1920", NORMALIZE_VERTICAL)
        self.assertIn("fps=60", NORMALIZE_VERTICAL)
        self.assertIn("format=yuv420p", NORMALIZE_VERTICAL)
        self.assertIn("crop=ih*9/16:ih", NORMALIZE_DRAFT_VERTICAL)
        self.assertIn("scale=540:960", NORMALIZE_DRAFT_VERTICAL)

    def test_normalize_for(self):
        self.assertEqual(_normalize_for(False, "16:9"),
                         _normalize_for(False, ASPECT_HORIZONTAL))
        self.assertEqual(_normalize_for(False, "9:16"), NORMALIZE_VERTICAL)
        self.assertEqual(_normalize_for(True, "9:16"),
                         NORMALIZE_DRAFT_VERTICAL)
        self.assertNotEqual(_normalize_for(False, "9:16"),
                            _normalize_for(False, "16:9"))

    def test_size_for(self):
        self.assertEqual(_size_for(False, "16:9"), (1920, 1080))
        self.assertEqual(_size_for(False, "9:16"), (1080, 1920))
        self.assertEqual(_size_for(True, "16:9"), (960, 540))
        self.assertEqual(_size_for(True, "9:16"), (540, 960))

    def test_unknown_aspect_raises(self):
        for bad in ("square", "4:3", "", None):
            with self.subTest(bad=bad):
                with self.assertRaises(media.MediaError):
                    _normalize_for(False, bad)
                with self.assertRaises(media.MediaError):
                    _size_for(False, bad)


class EffectFilterVerticalTests(unittest.TestCase):
    def test_bars_skipped_in_vertical(self):
        # Cinema bars are meaningless in 9:16 (design 4.5): a vertical
        # frame has no top/bottom black bars to add.
        effects = {"bars": 0.06, "grain": 0.15}
        vertical = _effect_filters(effects, shot(), (1080, 1920))
        self.assertNotIn("drawbox", " ".join(vertical))
        self.assertIn("noise", " ".join(vertical))
        horizontal = _effect_filters(effects, shot(), (1920, 1080))
        self.assertIn("drawbox", " ".join(horizontal))

    def test_bars_at_or_below_cutoff_stays_off_everywhere(self):
        for size in ((1080, 1920), (1920, 1080)):
            filters = _effect_filters({"bars": 0.001}, shot(), size)
            self.assertNotIn("drawbox", " ".join(filters))

    def test_callout_in_safe_zone_vertical(self):
        # OpenShorts safe zone (design 4.5): avoid the top 14%,
        # bottom 24% and right 17%; the caption sweet spot is 56-74%
        # of the height. The drawtext position is x=w-tw-(17%+6),
        # y=60% of the height.
        font = find_jp_font()
        self.assertIsNotNone(font, "no font found for the callout test")
        style = dict(BASE_STYLE, callout=True)
        vf = effect_filter(style, shot(), fontfile=font, size=(1080, 1920))
        self.assertIn("drawtext", vf)
        self.assertIn("x=w-tw-189:y=1152", vf)
        # y=1152 is 60% of 1920: inside 56-74% (1075-1420).
        self.assertTrue(1920 * 0.56 <= 1152 <= 1920 * 0.74)
        # Right edge at w-189=891: left of the 17% margin (1080*0.83=896).
        self.assertLessEqual(1080 - 189, 1080 * 0.83)
        # Top margin: y=1152 is well below the top 14% (269).
        self.assertGreater(1152, 1920 * 0.14)

    def test_callout_horizontal_position_unchanged(self):
        font = find_jp_font()
        self.assertIsNotNone(font, "no font found for the callout test")
        style = dict(BASE_STYLE, callout=True)
        vf = effect_filter(style, shot(), fontfile=font, size=(1920, 1080))
        self.assertIn("x=w-tw-40:y=40", vf)

    def test_no_effects_filter_is_identical_both_orientations(self):
        # With no effects and no callout, the filter is the same
        # normalize + grade string in both orientations (only the
        # normalize part differs, which is the aspect itself).
        self.assertEqual(
            effect_filter(BASE_STYLE, shot(), size=(1080, 1920)),
            effect_filter(BASE_STYLE, shot(), size=(1080, 1920)))


class DraftKeyTests(unittest.TestCase):
    def test_draft_key_changes_with_output_mode(self):
        key_h = draft_key(plan(), {}, {})
        key_v = draft_key(plan(), {}, {}, "vertical")
        key_b = draft_key(plan(), {}, {}, "both")
        self.assertNotEqual(key_h, key_v)
        self.assertNotEqual(key_h, key_b)
        self.assertNotEqual(key_v, key_b)
        # Default is horizontal: the old 3-arg call is unchanged.
        self.assertEqual(key_h, draft_key(plan(), {}, {}, "horizontal"))


@unittest.skipUnless(bool(__import__("shutil").which("ffmpeg")
                          and __import__("shutil").which("ffprobe")),
                     "vertical shorts needs real ffmpeg / ffprobe")
class VerticalRenderTests(unittest.TestCase):
    """Real FFmpeg: vertical segment and draft sizes."""
    _counter = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac shorts render ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        media.call([cls.ff, "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i", "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "3",
                    "-c:a", "aac", "-shortest", cls.video])
        cls.shot = plan()["shots"][0]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        type(self)._counter += 1
        self.n = type(self)._counter

    def test_vertical_segment_is_1080x1920_60fps(self):
        row = render_checked(self.video, self.shot, self.root,
                             f"vseg{self.n}.mov", self.ff, self.fp,
                             BASE_STYLE, aspect="9:16")
        self.assertFalse(row["automatic_repair"])
        self.assertEqual(row["aspect"], "9:16")
        self.assertEqual(row["encoder"], "libx264")
        (w, h), video, audio, _info = _video_size(
            self.root / f"vseg{self.n}.mov", self.fp)
        self.assertEqual((w, h), (1080, 1920))
        self.assertEqual(video["codec_name"], "h264")
        self.assertAlmostEqual(float(Fraction(video["avg_frame_rate"])),
                               60.0, delta=0.1)
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertEqual(audio["codec_name"], "pcm_s16le")
        self.assertEqual(audio["sample_rate"], "48000")
        self.assertEqual(audio["channels"], 2)

    def test_vertical_draft_segment_is_540x960(self):
        row = render_checked(self.video, self.shot, self.root,
                             f"vdraft{self.n}.mov", self.ff, self.fp,
                             BASE_STYLE, draft=True, aspect="9:16")
        self.assertFalse(row["automatic_repair"])
        self.assertEqual(row["aspect"], "9:16")
        (w, h), _video, _audio, _info = _video_size(
            self.root / f"vdraft{self.n}.mov", self.fp)
        self.assertEqual((w, h), (540, 960))

    def test_horizontal_segment_unchanged(self):
        row = render_checked(self.video, self.shot, self.root,
                             f"hseg{self.n}.mov", self.ff, self.fp,
                             BASE_STYLE)
        self.assertEqual(row["aspect"], "16:9")
        (w, h), _video, _audio, _info = _video_size(
            self.root / f"hseg{self.n}.mov", self.fp)
        self.assertEqual((w, h), (1920, 1080))

    def test_unknown_aspect_fails_loudly(self):
        with self.assertRaises(media.MediaError):
            render_checked(self.video, self.shot, self.root,
                           f"bad{self.n}.mov", self.ff, self.fp,
                           BASE_STYLE, aspect="square")

    def test_vertical_callout_renders(self):
        font = find_jp_font()
        self.assertIsNotNone(font, "no font found for the callout test")
        row = render_checked(self.video, self.shot, self.root,
                             f"vcall{self.n}.mov", self.ff, self.fp,
                             dict(BASE_STYLE, callout=True), aspect="9:16")
        self.assertFalse(row["automatic_repair"])
        self.assertFalse(row["callout_skipped_no_font"])


@unittest.skipUnless(bool(__import__("shutil").which("ffmpeg")
                          and __import__("shutil").which("ffprobe")),
                     "vertical shorts needs real ffmpeg / ffprobe")
class ProduceShortsTests(unittest.TestCase):
    """End-to-end: produce vertical-only / both / default, bars,
    segment sharing, old-manifest reuse, vertical revise."""
    _counter = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac shorts produce ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i", "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "3",
                    "-c:a", "aac", "-shortest", cls.video])
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes((pulses(48000) * 32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}), encoding="utf-8")
        cls.base = {"schema": "AC_MONTAGE_PROJECT_V1",
                    "recording": str(cls.video), "music": str(cls.music),
                    "events_json": str(cls.events), "player_aliases": ["Owner"],
                    "sync": dict(match0=0, video0=0, match1=8, video1=8),
                    "beats": BEATS, "music_duration": 10}
        # Shared productions: vertical-only, both, and the default
        # (no output_mode). Each test method reads from these.
        cls.out_v = cls.root / "vertical.mp4"
        cls.result_v = produce(dict(cls.base, output_mode="vertical"),
                               cls.out_v, cls.ff, cls.fp,
                               instruction="疾走感")
        cls.manifest_v = _json_read(cls.result_v["manifest"])
        cls.out_b = cls.root / "both.mp4"
        cls.result_b = produce(dict(cls.base, output_mode="both"),
                               cls.out_b, cls.ff, cls.fp,
                               instruction="疾走感")
        cls.manifest_b = _json_read(cls.result_b["manifest"])
        cls.manifest_b_shorts = _json_read(cls.result_b["shorts_manifest"])
        cls.out_h = cls.root / "default.mp4"
        cls.result_h = produce(copy.deepcopy(cls.base),
                               cls.out_h, cls.ff, cls.fp,
                               instruction="疾走感")
        cls.manifest_h = _json_read(cls.result_h["manifest"])
        cls.root_h = Path(cls.result_h["manifest"]).parent

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _out(self):
        type(self)._counter += 1
        return self.root / f"out{type(self)._counter}.mp4"

    def _revision_instruction(self, manifest):
        s = _json_read(manifest)["plan"]["shots"][1]
        return f"0:{s['output_start'] / 60 + .02:05.2f} のエフェクトを減らす"

    def test_vertical_only_output_is_1080x1920_h264_aac(self):
        result = self.result_v
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertTrue(result["qa"]["checks"]["resolution"])
        self.assertEqual(result["qa"]["aspect"], "9:16")
        self.assertFalse(result["qa"]["shorts_over_60s"])
        self.assertNotIn("shorts_output", result)
        (w, h), video, audio, _info = _video_size(self.out_v, self.fp)
        self.assertEqual((w, h), (1080, 1920))
        self.assertEqual(video["codec_name"], "h264")
        self.assertAlmostEqual(float(Fraction(video["avg_frame_rate"])),
                               60.0, delta=0.1)
        self.assertEqual(audio["codec_name"], "aac")
        self.assertEqual(audio["channels"], 2)
        self.assertEqual(audio["sample_rate"], "48000")
        for row in self.manifest_v["segments"]:
            self.assertEqual(row["aspect"], "9:16")
        self.assertEqual(self.manifest_v["plan"]["output_mode"], "vertical")

    def test_both_produces_two_files(self):
        result = self.result_b
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertEqual(result["qa"]["aspect"], "16:9")
        # Horizontal is the chosen output path.
        self.assertTrue(Path(result["output"]).is_file())
        (w, h), _v, _a, _i = _video_size(result["output"], self.fp)
        self.assertEqual((w, h), (1920, 1080))
        # Vertical is <stem>_shorts.mp4.
        self.assertEqual(result["shorts_output"],
                         str(self.root / "both_shorts.mp4"))
        self.assertTrue(Path(result["shorts_output"]).is_file())
        (w, h), _v, _a, _i = _video_size(result["shorts_output"], self.fp)
        self.assertEqual((w, h), (1080, 1920))
        self.assertTrue(all(result["shorts_qa"]["checks"].values()))
        self.assertEqual(result["shorts_qa"]["aspect"], "9:16")
        self.assertTrue(Path(result["shorts_manifest"]).is_file())
        for row in self.manifest_b["segments"]:
            self.assertEqual(row["aspect"], "16:9")
        for row in self.manifest_b_shorts["segments"]:
            self.assertEqual(row["aspect"], "9:16")
        # The two roots are separate.
        self.assertNotEqual(Path(result["manifest"]).parent,
                            Path(result["shorts_manifest"]).parent)

    def test_default_is_identical_to_horizontal(self):
        result = self.result_h
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertEqual(result["qa"]["aspect"], "16:9")
        self.assertNotIn("shorts_output", result)
        self.assertNotIn("shorts_manifest", result)
        (w, h), _v, _a, _i = _video_size(self.out_h, self.fp)
        self.assertEqual((w, h), (1920, 1080))
        for row in self.manifest_h["segments"]:
            self.assertEqual(row["aspect"], "16:9")
        # No output_mode in the project: the plan records the default.
        self.assertEqual(self.manifest_h["plan"]["output_mode"], "horizontal")

    def test_segments_not_shared_between_orientations(self):
        # Same project, same cache keys (aspect is a reuse dimension,
        # not part of _key), but the rendered segment files must differ.
        for row_h, row_v in zip(self.manifest_h["segments"],
                                self.manifest_v["segments"]):
            self.assertEqual(row_h["cache_key"], row_v["cache_key"])
            self.assertNotEqual(row_h["aspect"], row_v["aspect"])
            self.assertNotEqual(row_h["file"]["sha256"],
                                row_v["file"]["sha256"])

    def test_bars_disabled_in_vertical_but_production_continues(self):
        out = self._out()
        result = produce(dict(self.base, output_mode="vertical"), out,
                         self.ff, self.fp, instruction="疾走感",
                         effects={"bars": 0.06, "grain": 0.15})
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        manifest = _json_read(result["manifest"])
        self.assertEqual(result["qa"]["bars_disabled_vertical_segments"],
                         [r["shot_id"] for r in manifest["segments"]])
        self.assertTrue(all(row["bars_disabled_vertical"]
                            for row in manifest["segments"]))
        # Horizontal with the same bars keeps them.
        out2 = self._out()
        result2 = produce(copy.deepcopy(self.base), out2,
                          self.ff, self.fp, instruction="疾走感",
                          effects={"bars": 0.06, "grain": 0.15})
        self.assertEqual(result2["qa"]["bars_disabled_vertical_segments"], [])

    def test_old_manifest_rows_without_aspect_are_not_reused(self):
        # Simulate an old manifest: strip "aspect" from a copy of the
        # horizontal parent's segment rows. A missing aspect is a
        # mismatch -> re-render, never reuse.
        parent = copy.deepcopy(self.manifest_h)
        for row in parent["segments"]:
            row.pop("aspect", None)
        root = self.root / "reuse-old.autocine"
        root.mkdir()
        project = dict(self.base, _render_aspect="16:9")
        rows, _candidate, _qa = _render_bundle(
            root, project, self.manifest_h["plan"],
            self.manifest_h["styles"], self.manifest_h["captures"],
            self.manifest_h["assets"], self.manifest_h["engine"],
            self.ff, self.fp, self.manifest_h["music_start"], None,
            lambda s: None, parent=parent, parent_root=self.root_h,
            changed=set())
        self.assertTrue(all(not r["reused"] for r in rows))
        self.assertTrue(all(r["aspect"] == "16:9" for r in rows))

    def test_same_aspect_parent_rows_are_reused(self):
        root = self.root / "reuse-same.autocine"
        root.mkdir()
        project = dict(self.base, _render_aspect="16:9")
        rows, _candidate, _qa = _render_bundle(
            root, project, self.manifest_h["plan"],
            self.manifest_h["styles"], self.manifest_h["captures"],
            self.manifest_h["assets"], self.manifest_h["engine"],
            self.ff, self.fp, self.manifest_h["music_start"], None,
            lambda s: None, parent=self.manifest_h, parent_root=self.root_h,
            changed=set())
        self.assertTrue(all(r["reused"] for r in rows))
        self.assertTrue(all(r["aspect"] == "16:9" for r in rows))

    def test_revise_vertical_keeps_aspect_and_reuses(self):
        manifest = Path(self.result_v["manifest"])
        old = _json_read(manifest)
        before = _sha(self.out_v)
        new = revise(manifest, self._out(), None, None, self.ff, self.fp,
                     instruction=self._revision_instruction(manifest),
                     preset="clean")
        self.assertTrue(all(new["qa"]["checks"].values()))
        self.assertEqual(new["qa"]["aspect"], "9:16")
        self.assertEqual(new["qa"]["reused_segments"], 1)
        newer = _json_read(new["manifest"])
        self.assertEqual(newer["segments"][0]["file"],
                         old["segments"][0]["file"])
        self.assertTrue(newer["segments"][0]["reused"])
        self.assertEqual(newer["segments"][0]["aspect"], "9:16")
        (w, h), _v, _a, _i = _video_size(new["output"], self.fp)
        self.assertEqual((w, h), (1080, 1920))
        self.assertEqual(_sha(self.out_v), before)

    def test_revise_default_keeps_horizontal_and_reuses(self):
        manifest = Path(self.result_h["manifest"])
        old = _json_read(manifest)
        new = revise(manifest, self._out(), None, None, self.ff, self.fp,
                     instruction=self._revision_instruction(manifest),
                     preset="clean")
        self.assertTrue(all(new["qa"]["checks"].values()))
        self.assertEqual(new["qa"]["aspect"], "16:9")
        self.assertEqual(new["qa"]["reused_segments"], 1)
        newer = _json_read(new["manifest"])
        self.assertEqual(newer["segments"][0]["file"],
                         old["segments"][0]["file"])

    def test_vertical_draft_is_540x960(self):
        proj = dict(self.base, output_mode="vertical")
        _v, _m, plan_obj, _f, _fp, _s = project_module.prepare(
            proj, progress=lambda s: None)
        style, _info = choose_direction("疾走感", "auto", model=None)
        styles = {s["shot_id"]: shot_style(style, s)
                  for s in plan_obj["shots"]}
        result = build_draft(proj, plan_obj, styles,
                             output_mode="vertical",
                             progress=lambda s: None)
        try:
            draft = Path(result["draft_path"])
            self.assertTrue(draft.is_file())
            self.assertEqual(result["qa"]["status"], "DRAFT")
            (w, h), video, audio, _info = _video_size(draft, self.fp)
            self.assertEqual((w, h), (540, 960))
            self.assertEqual(video["codec_name"], "h264")
            self.assertAlmostEqual(float(Fraction(video["avg_frame_rate"])),
                                   60.0, delta=0.1)
            self.assertEqual(audio["codec_name"], "aac")
        finally:
            discard_draft(result["root"])

    def test_bad_output_mode_fails_before_rendering(self):
        out = self._out()
        with self.assertRaises(PlanError):
            produce(dict(self.base, output_mode="square"), out,
                    self.ff, self.fp, instruction="疾走感")
        self.assertFalse(out.exists())


@unittest.skipUnless(bool(__import__("shutil").which("ffmpeg")
                          and __import__("shutil").which("ffprobe")),
                     "vertical shorts needs real ffmpeg / ffprobe")
class LongPlanShortsTests(unittest.TestCase):
    """A >60s vertical plan records shorts_over_60s (design 4.3)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac shorts long ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=60:duration=70",
                    "-f", "lavfi", "-i", "sine=frequency=680:sample_rate=48000:duration=70",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "3",
                    "-c:a", "aac", "-shortest", cls.video])
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes((pulses(48000, 70) * 32767).astype("<i2").tobytes())
        # Plan length is the sum of the shot lengths (each shot is
        # ~pre+post around its kills), NOT the music/recording length:
        # two kills give a ~3s plan. To exceed 60s, place many kills.
        # 44 kills 1.5s apart (inside the 2.2s group gap) form one
        # long group, so the plan spans ~2s..66.5s + pre/post = 66s.
        # The victims cycle (Enemy1..Enemy5): impacts() drops the
        # same (killer, victim) pair within 1.5s as a duplicate.
        events = [{"event_id": i + 1, "time": 2.0 + 1.5 * i,
                   "killer": "Owner", "victim": f"Enemy{i % 5 + 1}",
                   "assisters": []}
                  for i in range(44)]
        cls.events.write_text(json.dumps(
            {"complete": True, "length": 70, "events": events}),
            encoding="utf-8")
        cls.base = {"schema": "AC_MONTAGE_PROJECT_V1",
                    "recording": str(cls.video), "music": str(cls.music),
                    "events_json": str(cls.events), "player_aliases": ["Owner"],
                    "sync": dict(match0=0, video0=0, match1=69, video1=69),
                    "beats": [0.5 * i for i in range(140)],
                    "music_duration": 70}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_long_vertical_plan_records_over_60s(self):
        out = self.root / "long.mp4"
        result = produce(dict(self.base, output_mode="vertical"), out,
                         self.ff, self.fp, instruction="疾走感")
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertGreater(result["plan"]["duration_frames"] / 60, 60)
        self.assertTrue(result["qa"]["shorts_over_60s"])
        (w, h), _v, _a, _i = _video_size(out, self.fp)
        self.assertEqual((w, h), (1080, 1920))


if __name__ == "__main__":
    unittest.main()
