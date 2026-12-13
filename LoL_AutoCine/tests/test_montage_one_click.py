"""GUI one-click production tests.

New test file for effects-nvenc-shorts-design.md section 5 (d).
Existing tests/test_montage_*.py files are NOT edited (test-file policy,
2026-12-09).

Covers:
* preset save/load round-trip (all settings restored), bad schema /
  corrupt JSON / wrong types fail loudly, missing fields get defaults,
  extra fields are ignored
* preset name sanitising (empty, _last, path separators rejected)
* list_presets (empty folder, _last excluded)
* restore_values: a missing asset file is emptied and listed; an
  existing asset is kept; approval keys are never in a preset
  (validate_preset_values drops unknown keys, so even a hand-edited
  preset cannot smuggle an approval in)
* one_click_output_path: create-only numbering (_2, _3...), the
  .autocine root counts as a clash, "both" mode also avoids a
  _shorts.mp4 clash, a missing output folder fails loudly
* mode helpers: おまかせ ignores the instruction, 指示する uses it,
  部分修正 never starts a full production (mode_allows_production)
* resolve_one_click_source: _last.json, selected preset, first run
* project_from_fields / _snapshot: project_preset passthrough
* real FFmpeg end-to-end: save a preset from synthetic fixtures,
  load + restore + resolve the output path, produce() succeeds, the
  manifest records the preset name, and a second one-click run gets
  the _2 path (never overwrites)

The tkinter wiring itself (dialog layout, button states, the 3D
filming confirmation dialogs) cannot run headlessly on this VM:
one-click delegates to the ordinary Studio.start() flow, so the
confirmation dialogs are reached by the same code path as the normal
"Montage制作開始" button. The dialog look/feel and the one-click
operation feel are PC batch-test items.

Run from this directory (the oneclick-step1 staging root):
    python3 tests/test_montage_one_click.py
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.desktop import project_from_fields
from montage_studio.oneclick import (
    LAST_PRESET_NAME, MODE_AUTO, MODE_INSTRUCTED, MODE_PARTIAL,
    PRESET_SCHEMA, instruction_for_mode, list_presets, load_preset,
    mode_allows_production, one_click_output_path, preset_path,
    resolve_one_click_source, restore_values, save_preset,
    validate_preset_values)
from montage_studio.planner import PlanError
from montage_studio.production import _json_read, _snapshot, produce
from montage_studio import media
from test_montage_studio_preview import BEATS, EVENTS, pulses


def _values(**overrides):
    """Minimal field values for project_from_fields."""
    values = {"recording": "rec.mp4", "music": "song.wav",
              "events_json": "events.json", "aliases": "Owner",
              "match0": "0", "video0": "0", "match1": "8", "video1": "8"}
    values.update(overrides)
    return values


def _preset_values(**overrides):
    """A complete preset values dict (as saved by the GUI)."""
    values = validate_preset_values({
        "recording": "rec.mp4", "music": "song.wav",
        "events_json": "events.json", "aliases": "Owner",
        "output_dir": "/tmp", "mode": "auto",
        "effects": {"flash": 0.55}, "callout": True})
    values.update(overrides)
    return values


class PresetSaveLoadTests(unittest.TestCase):
    def test_save_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            values = _preset_values(project_preset="いつもの",
                                    instruction="派手に",
                                    capture_scope="first",
                                    output_mode="both")
            path = save_preset(Path(tmp) / "preset.json", values)
            loaded = load_preset(path)
            self.assertEqual(loaded, validate_preset_values(values))
            self.assertEqual(loaded["project_preset"], "いつもの")
            self.assertEqual(loaded["effects"], {"flash": 0.55})
            self.assertTrue(loaded["callout"])
            self.assertEqual(loaded["output_mode"], "both")

    def test_load_missing_file_raises_filenotfound(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                load_preset(Path(tmp) / "nope.json")

    def test_load_bad_schema_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"schema": "OTHER",
                                       "values": {}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_preset(bad)
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_preset(corrupt)
            notdict = Path(tmp) / "notdict.json"
            notdict.write_text(json.dumps([1, 2]), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_preset(notdict)

    def test_missing_fields_get_defaults(self):
        loaded = validate_preset_values({"recording": "rec.mp4"})
        self.assertEqual(loaded["input_mode"], "both")
        self.assertEqual(loaded["encoder_policy"], "auto")
        self.assertEqual(loaded["output_mode"], "horizontal")
        self.assertEqual(loaded["mode"], "auto")
        self.assertTrue(loaded["climax_align"])
        self.assertEqual(loaded["music_start"], "0")
        self.assertEqual(loaded["effects"], {})
        self.assertEqual(loaded["project_preset"], "")

    def test_extra_fields_ignored(self):
        loaded = validate_preset_values({"recording": "r.mp4",
                                         "future_key": "x",
                                         "approved_blue": True})
        self.assertNotIn("future_key", loaded)
        self.assertNotIn("approved_blue", loaded)

    def test_wrong_type_raises(self):
        with self.assertRaises(ValueError):
            validate_preset_values({"music_start": 0})
        with self.assertRaises(ValueError):
            validate_preset_values({"include_deaths": "yes"})
        with self.assertRaises(ValueError):
            validate_preset_values({"effects": ["flash"]})

    def test_bad_enum_raises(self):
        for key, bad in (("output_mode", "square"), ("mode", "warp"),
                         ("input_mode", "sideways"),
                         ("encoder_policy", "gpu"),
                         ("preset", "fancy"),
                         ("capture_scope", "half"),
                         ("model", "gpt-9")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_preset_values({key: bad})

    def test_bad_effects_raise(self):
        with self.assertRaises(ValueError):
            validate_preset_values({"effects": {"not_an_effect": 0.5}})
        with self.assertRaises(ValueError):
            validate_preset_values({"effects": {"flash": 1.5}})
        with self.assertRaises(ValueError):
            validate_preset_values({"effects": {"flash": "strong"}})


class PresetNameTests(unittest.TestCase):
    def test_sanitize_preset_name(self):
        self.assertEqual(preset_path("/tmp", "いつもの").name, "いつもの.json")
        self.assertEqual(preset_path("/tmp", "  name  ").name, "name.json")
        for bad in ("", "   ", LAST_PRESET_NAME, "a/b", "a\\b", ".", ".."):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                preset_path("/tmp", bad)

    def test_list_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(list_presets(tmp), [])
            save_preset(Path(tmp) / "b.json", {"recording": "r.mp4"})
            save_preset(Path(tmp) / "a.json", {"recording": "r.mp4"})
            save_preset(Path(tmp) / "_last.json", {"recording": "r.mp4"})
            (Path(tmp) / "notes.txt").write_text("x", encoding="utf-8")
            self.assertEqual(list_presets(tmp), ["a", "b"])
            self.assertEqual(list_presets(Path(tmp) / "no-such-dir"), [])


class RestoreValuesTests(unittest.TestCase):
    def test_missing_asset_emptied_and_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "song.wav"
            real.write_bytes(b"x")
            values, missing = restore_values({
                "recording": str(Path(tmp) / "gone.mp4"),
                "music": str(real),
                "events_json": str(Path(tmp) / "gone.json")})
            self.assertEqual(values["recording"], "")
            self.assertEqual(values["events_json"], "")
            self.assertEqual(values["music"], str(real))
            self.assertEqual(missing, ["recording", "events_json"])

    def test_existing_assets_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "rec.mp4"
            real.write_bytes(b"x")
            values, missing = restore_values({"recording": str(real)})
            self.assertEqual(values["recording"], str(real))
            self.assertEqual(missing, [])

    def test_approvals_never_in_a_preset(self):
        # Even a hand-edited preset cannot smuggle an approval in:
        # unknown keys are dropped at load time.
        loaded = validate_preset_values(
            {"approved_blue": True, "approved_red": True,
             "approved": {"BLUE": ["third"]}})
        self.assertNotIn("approved_blue", loaded)
        self.assertNotIn("approved_red", loaded)
        self.assertNotIn("approved", loaded)


class OutputPathTests(unittest.TestCase):
    def test_first_run_uses_stem_montage(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "game.mp4"
            rec.write_bytes(b"x")
            out = one_click_output_path(tmp, str(rec))
            self.assertEqual(out, str(Path(tmp) / "game_montage.mp4"))

    def test_numbering_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "game.mp4"
            rec.write_bytes(b"x")
            first = one_click_output_path(tmp, str(rec))
            Path(first).write_bytes(b"x")
            second = one_click_output_path(tmp, str(rec))
            self.assertEqual(second, str(Path(tmp) / "game_montage_2.mp4"))
            Path(second).write_bytes(b"x")
            third = one_click_output_path(tmp, str(rec))
            self.assertEqual(third, str(Path(tmp) / "game_montage_3.mp4"))

    def test_autocine_root_counts_as_clash(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "game.mp4"
            rec.write_bytes(b"x")
            (Path(tmp) / "game_montage.autocine").mkdir()
            out = one_click_output_path(tmp, str(rec))
            self.assertEqual(out, str(Path(tmp) / "game_montage_2.mp4"))

    def test_both_mode_avoids_shorts_clash(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "game.mp4"
            rec.write_bytes(b"x")
            (Path(tmp) / "game_montage_shorts.mp4").write_bytes(b"x")
            out = one_click_output_path(tmp, str(rec), "both")
            self.assertEqual(out, str(Path(tmp) / "game_montage_2.mp4"))
            # Horizontal mode does not care about the shorts sibling.
            out_h = one_click_output_path(tmp, str(rec), "horizontal")
            self.assertEqual(out_h, str(Path(tmp) / "game_montage.mp4"))

    def test_output_dir_fallback_is_recording_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "sub" / "game.mp4"
            rec.parent.mkdir()
            rec.write_bytes(b"x")
            out = one_click_output_path("", str(rec))
            self.assertEqual(out, str(rec.parent / "game_montage.mp4"))

    def test_missing_output_dir_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "game.mp4"
            rec.write_bytes(b"x")
            with self.assertRaises(PlanError):
                one_click_output_path(str(Path(tmp) / "no-such-dir"),
                                      str(rec))

    def test_empty_recording_stem_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PlanError):
                one_click_output_path(tmp, "")


class ModeTests(unittest.TestCase):
    def test_instruction_for_mode(self):
        self.assertEqual(instruction_for_mode(MODE_AUTO, "派手に"), "")
        self.assertEqual(instruction_for_mode(MODE_INSTRUCTED, "派手に"),
                         "派手に")
        self.assertEqual(instruction_for_mode(MODE_PARTIAL, "派手に"),
                         "派手に")
        with self.assertRaises(ValueError):
            instruction_for_mode("warp", "x")

    def test_mode_allows_production(self):
        self.assertEqual(mode_allows_production(MODE_AUTO), (True, ""))
        self.assertEqual(mode_allows_production(MODE_INSTRUCTED),
                         (True, ""))
        ok, msg = mode_allows_production(MODE_PARTIAL)
        self.assertFalse(ok)
        self.assertIn("部分修正", msg)
        with self.assertRaises(ValueError):
            mode_allows_production("warp")


class OneClickSourceTests(unittest.TestCase):
    def test_first_run_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(resolve_one_click_source(tmp))

    def test_last_json_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            last = Path(tmp) / "_last.json"
            save_preset(last, {"recording": "r.mp4"})
            self.assertEqual(resolve_one_click_source(tmp), last)

    def test_selected_preset_wins_over_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_preset(Path(tmp) / "_last.json", {"recording": "r.mp4"})
            named = save_preset(Path(tmp) / "named.json",
                                {"recording": "s.mp4"})
            self.assertEqual(resolve_one_click_source(tmp, "named"), named)
            self.assertIsNone(resolve_one_click_source(tmp, "gone"))


class ProjectPresetPassthroughTests(unittest.TestCase):
    def test_project_from_fields_defaults_empty(self):
        self.assertEqual(project_from_fields(_values())["project_preset"],
                         "")

    def test_project_from_fields_keeps_name(self):
        project = project_from_fields(
            _values(project_preset="いつもの"))
        self.assertEqual(project["project_preset"], "いつもの")

    def test_snapshot_keeps_project_preset(self):
        # _snapshot resolves asset paths via media.local_file, so the
        # files must exist (empty files are enough: only existence is
        # checked here, no decoding happens).
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("rec.mp4", "song.wav", "events.json"):
                (Path(tmp) / name).touch()
            values = _values(
                recording=str(Path(tmp) / "rec.mp4"),
                music=str(Path(tmp) / "song.wav"),
                events_json=str(Path(tmp) / "events.json"),
                project_preset="いつもの")
            project = project_from_fields(values)
            kept = _snapshot(project)
            self.assertEqual(kept["project_preset"], "いつもの")
            # And a project without the key snapshots fine.
            plain = project_from_fields(_values(
                recording=str(Path(tmp) / "rec.mp4"),
                music=str(Path(tmp) / "song.wav"),
                events_json=str(Path(tmp) / "events.json")))
            self.assertEqual(_snapshot(plain)["project_preset"], "")


class OneClickEndToEndTests(unittest.TestCase):
    """Real FFmpeg: save a preset from synthetic fixtures, load +
    restore + resolve the output path, produce() succeeds, the
    manifest records the preset name, and a second run gets _2."""
    _counter = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac oneclick e2e ")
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
        cls.projects = cls.root / "projects"
        cls.projects.mkdir()
        cls.values = validate_preset_values({
            "recording": str(cls.video), "music": str(cls.music),
            "events_json": str(cls.events), "aliases": "Owner",
            "match0": "0", "video0": "0", "match1": "8", "video1": "8",
            "output_dir": str(cls.root), "mode": "auto",
            "project_preset": "いつもの"})
        cls.preset_file = save_preset(cls.projects / "preset.json",
                                      cls.values)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_preset_produce_flow(self):
        # One-click step 1-2: load + restore (nothing is missing).
        values = load_preset(self.preset_file)
        values, missing = restore_values(values)
        self.assertEqual(missing, [])
        # Step 3: output path, create-only numbering.
        out = one_click_output_path(values["output_dir"],
                                    values["recording"],
                                    values["output_mode"])
        self.assertEqual(out, str(self.root / "recording_montage.mp4"))
        # Step 4: the ordinary project build + produce.
        project = project_from_fields({
            **{k: values[k] for k in (
                "recording", "music", "events_json", "aliases",
                "match0", "video0", "match1", "video1")},
            "music_start": values["music_start"],
            "project_preset": values["project_preset"],
            "encoder_policy": values["encoder_policy"],
            "output_mode": values["output_mode"]})
        result = produce(project, out, self.ff, self.fp,
                         instruction="", preset="auto")
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(Path(out).is_file())
        manifest = _json_read(result["manifest"])
        self.assertEqual(manifest["project"]["project_preset"], "いつもの")
        # A second one-click run never overwrites the first output.
        again = one_click_output_path(values["output_dir"],
                                      values["recording"],
                                      values["output_mode"])
        self.assertEqual(again,
                         str(self.root / "recording_montage_2.mp4"))


if __name__ == "__main__":
    unittest.main()
