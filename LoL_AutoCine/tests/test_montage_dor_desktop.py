"""Tests for dor.gg JSON desktop integration (dor-json-design.md step 3).

New test file; existing tests/test_montage_*.py files are NOT edited
(test-file policy, 2026-12-09). All fixtures are synthetic: same shape
as the real dor.gg files, but no real player names, ids or match data.

* project_from_fields() sync_source="dor" -> sync + DOR_JSON, no OCR
* simple screen material switch (dor.gg / ROFL) with state preserved
* dor load fills fields, auto-selects target, kill list + exclusion
* production start / preview use JSON sync, never OCR fallback
* extreme-offset confirmation, capture forbidden, warnings display
* detailed hand-edits fall back to manual; preset restore handling

Run from the staging root:
    xvfb-run -a python3 tests/test_montage_dor_desktop.py
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import desktop
from montage_studio.desktop import project_from_fields

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}


def total_events():
    return {
        "playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
        "totalEvents": [
            {"EventID": 0, "EventName": "GameStart", "EventTime": 0.02},
            {"EventID": 1, "EventName": "ChampionKill", "EventTime": 100.0,
             "KillerName": "Ben", "VictimName": "Fay",
             "Assisters": ["Aki"]},
            {"EventID": 2, "EventName": "ChampionKill", "EventTime": 200.0,
             "KillerName": "Aki", "VictimName": "Fay",
             "Assisters": ["Ben"]},
            {"EventID": 3, "EventName": "ChampionKill", "EventTime": 205.0,
             "KillerName": "Aki", "VictimName": "Gil", "Assisters": []},
            {"EventID": 4, "EventName": "GameEnd", "EventTime": 600.0,
             "Result": "Win"},
        ],
        "playerPuuidMap": {},
    }


def clip_events(app_version="1.9.4", assist_diff_clips=0):
    data = {
        "2026-01-01 10-00-00.mp4": {
            "clipData": {"eventType": "Full", "clipEndTime": 602.5},
            "eventData": [],
        },
        "basicGameData": {
            "summonerName": "Aki#001", "champion": "Ahri",
            "matchId": 12345, "appVersion": app_version,
        },
    }
    for i in range(assist_diff_clips):
        # Highlight assist list disagrees with totalEvents (warning
        # only, design section 5); duplicated on purpose for dedupe.
        data[f"DOR 2026-01-01 10-03-3{i}.mp4"] = {
            "clipData": {"eventType": "Kill",
                         "recOffsetSec": 180.0 + i,
                         "clipEndTime": 205.5 + i},
            "eventData": [
                {"EventID": 2, "EventName": "ChampionKill",
                 "EventTime": 200.0, "KillerName": "Ahri",
                 "VictimName": "Fiora", "Assisters": []},
            ],
        }
    return data


# Full clipEndTime 602.5 + offset 8.5 = recording duration 611.0.
DURATION = 611.0
RECORDING_NAME = "2026-01-01 10-00-00.mp4"


def _values(**overrides):
    values = {
        "recording": "recording.mp4", "music": "music.wav",
        "events_json": "events.json", "aliases": "Aki, Aki#001",
        "input_mode": "both", "auto_sync": False, "auto_clock": False,
        "same_match": False, "match0": "0", "video0": "8.5",
        "match1": "602.5", "video1": "611", "music_start": "0",
    }
    values.update(overrides)
    return values


class DorProjectFromFieldsTests(unittest.TestCase):
    def test_dor_sync_source_builds_sync_and_method(self):
        project = project_from_fields(_values(sync_source="dor"))
        self.assertEqual(project["sync_method"], "DOR_JSON")
        self.assertEqual(project["sync"], {"match0": 0.0, "video0": 8.5,
                                           "match1": 602.5,
                                           "video1": 611.0})
        self.assertNotIn("auto_sync", project)
        self.assertNotIn("clock_ocr", project)

    def test_dor_branch_wins_over_ocr_flags(self):
        # Even with OCR flags set, dor anchors are used and no
        # same-match confirmation is demanded.
        project = project_from_fields(_values(
            sync_source="dor", auto_sync=True, auto_clock=True,
            same_match=False))
        self.assertEqual(project["sync_method"], "DOR_JSON")
        self.assertNotIn("auto_sync", project)

    def test_dor_bad_anchors_have_japanese_error(self):
        with self.assertRaises(ValueError) as caught:
            project_from_fields(_values(sync_source="dor", match0=""))
        self.assertIn("秒数で入力してください", str(caught.exception))
        self.assertNotIn("could not convert", str(caught.exception))

    def test_manual_anchors_have_no_sync_method(self):
        project = project_from_fields(_values())
        self.assertIn("sync", project)
        self.assertNotIn("sync_method", project)


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


@unittest.skipUnless(HAS_DISPLAY, "no display (run under xvfb-run)")
class DorDesktopGuiTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.recording = self.dir / RECORDING_NAME
        self.recording.write_bytes(b"synthetic")
        self.music = self.dir / "song.wav"
        self.music.write_bytes(b"synthetic")
        self.output = self.dir / "out.mp4"
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root,
                             projects_dir=str(self.dir / "projects"))
        self.root.update_idletasks()
        self.warnings = []
        self.confirm_calls = []
        self.confirm_answer = True
        patcher = patch.object(
            desktop.messagebox, "showwarning",
            lambda title, msg, **k: self.warnings.append((title, msg)))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(
            desktop.messagebox, "askyesno",
            lambda title, msg, **k: (
                self.confirm_calls.append((title, msg)),
                self.confirm_answer)[1])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    # -- helpers -----------------------------------------------------

    def _write_dor_files(self, **clip_kwargs):
        (self.dir / "TotalEvents.json").write_text(
            json.dumps(total_events()), encoding="utf-8")
        (self.dir / "ClipEvents.json").write_text(
            json.dumps(clip_events(**clip_kwargs)), encoding="utf-8")

    def _pump_until(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.root.update()
            self.studio.poll()
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def _load_dor(self, duration=DURATION, **clip_kwargs):
        self._write_dor_files(**clip_kwargs)
        self.studio._start_dor_load(
            self.recording, self.dir / "TotalEvents.json",
            self.dir / "ClipEvents.json", duration=duration)
        ok = self._pump_until(
            lambda: self.studio.dor_flow.export is not None
            or bool(self.warnings))
        self.assertTrue(ok, "dor load did not finish")
        self.assertEqual(self.warnings, [])
        self.root.update_idletasks()

    def _switch_material(self, material):
        self.studio.material_source.set(material)
        self.studio._on_material_source_changed()
        self.root.update_idletasks()

    def _start_capturing(self):
        """Run start() with produce stubbed; return captured kwargs."""
        captured = {}

        def fake_produce(project, output, **kwargs):
            captured["project"] = project
            captured["output"] = output
            captured.update(kwargs)
            return {}

        self.studio.fields["music"].set(str(self.music))
        self.studio.fields["output"].set(str(self.output))
        with patch.object(desktop, "produce", fake_produce):
            self.studio._launch = lambda job: job(
                self.studio.stop, lambda s: None)
            self.studio.start()
        return captured

    # -- material switch ---------------------------------------------

    def test_default_material_combined_and_switch_shows_dor(self):
        studio = self.studio
        # One-screen spec: combined (dor + replay) is the initial
        # material, so both groups show and the recording is chosen
        # in the dor step, not step 4.
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertEqual(studio._simple_replay_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "grid")
        self.assertEqual(studio._simple_rec_row.winfo_manager(), "")

        self._switch_material("dor")
        self.assertEqual(studio._simple_replay_group.winfo_manager(), "")
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "grid")
        # Recording is chosen in dor step 1; step 4 is music only.
        self.assertEqual(studio._simple_rec_row.winfo_manager(), "")
        self.assertEqual(studio._simple_step4_label.cget("text"),
                         "④ 楽曲を選ぶ")
        self.assertEqual(studio._simple_music_row.winfo_manager(), "grid")

        self._switch_material("replay")
        self.assertEqual(studio._simple_replay_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_rec_row.winfo_manager(), "grid")
        self.assertEqual(studio._simple_step4_label.cget("text"),
                         "④ 録画と楽曲を選ぶ")

    def test_input_modes_hide_material_groups(self):
        studio = self.studio
        self._switch_material("dor")
        studio.input_mode.set("recording_only")
        studio.toggle_input_mode()
        self.root.update_idletasks()
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "")
        self.assertEqual(studio._simple_material_row.winfo_manager(), "")
        self.assertEqual(
            studio._simple_recording_only_note.winfo_manager(), "grid")
        studio.input_mode.set("replay_only")
        studio.toggle_input_mode()
        self.root.update_idletasks()
        # Replay-only always uses the replay steps, dor state kept.
        self.assertEqual(studio._simple_replay_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "")
        studio.input_mode.set("both")
        studio.toggle_input_mode()
        self.root.update_idletasks()
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "grid")

    # -- dor load ------------------------------------------------------

    def test_dor_load_fills_fields_and_auto_selects(self):
        self._switch_material("dor")
        self._load_dor()
        studio = self.studio
        self.assertEqual(studio.dor_flow.offset, 8.5)
        self.assertTrue(studio.dor_flow.auto_selected)
        self.assertEqual(studio.fields["recording"].get(),
                         str(self.recording))
        export = Path(studio.fields["events_json"].get())
        self.assertEqual(export.name,
                         "2026-01-01 10-00-00.dor-events.json")
        self.assertTrue(export.is_file())
        self.assertEqual(studio.fields["aliases"].get(), "Aki, Aki#001")
        self.assertEqual(
            [studio.fields[k].get()
             for k in ("match0", "video0", "match1", "video1")],
            ["0.000000", "8.500000", "602.500000", "611.000000"])
        self.assertIn("dor.gg JSON", studio.sync_status.get())
        self.assertIn("+8.50秒", studio.sync_status.get())
        self.assertEqual(studio._dor_player_list.size(), 10)
        self.assertIn("自動選択", studio._dor_player_note.cget("text"))
        self.assertEqual(studio._dor_kill_list.size(), 2)
        self.assertIn("Aki → Fay", studio._dor_kill_list.get(0))
        self.assertIn("ダブルキル", studio._dor_kill_list.get(1))
        self.assertIn("同期：dor.gg JSON",
                      studio._simple_dor_sync_label.cget("text"))
        self.assertEqual(studio._simple_dor_sync_label.winfo_manager(),
                         "pack")

    def test_dor_load_from_detailed_keeps_combined_material(self):
        studio = self.studio
        studio.edit_mode.set("detailed")
        studio.toggle_edit_mode()
        self._load_dor()
        # Initial material is combined; loading dor data no longer
        # switches to dor-only on its own.
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertEqual(studio.input_mode.get(), "both")
        self.assertEqual(studio.fields["aliases"].get(), "Aki, Aki#001")

    def test_material_switch_preserves_dor_state_and_fields(self):
        self._switch_material("dor")
        self._load_dor()
        self.studio.dor_flow.set_checked(2, False)
        self.studio._refresh_dor_kill_list()

        self._switch_material("replay")
        # Shared fields now belong to the replay material (empty);
        # dor state itself is untouched.
        self.assertEqual(self.studio.fields["recording"].get(), "")
        self.assertIsNotNone(self.studio.dor_flow.export)
        self.assertEqual(self.studio.dor_flow.excluded_event_ids(), [2])

        self._switch_material("dor")
        self.assertEqual(self.studio.fields["recording"].get(),
                         str(self.recording))
        self.assertEqual(self.studio.dor_flow.excluded_event_ids(), [2])
        self.assertTrue(
            self.studio._dor_kill_list.get(0).startswith("☐"))

    def test_dor_warnings_shown_and_deduplicated(self):
        self._switch_material("dor")
        self._load_dor(app_version="9.9.9", assist_diff_clips=2)
        label = self.studio._dor_warnings_label.cget("text")
        self.assertIn("未確認の dor.gg バージョン", label)
        # Two identical assist warnings collapse into one line.
        self.assertEqual(label.count("アシスト情報"), 1)
        log = self.studio.log.get("1.0", "end")
        self.assertIn("注意：", log)

    def test_out_of_range_kill_marked_and_assists_shared(self):
        self._switch_material("dor")
        # Late recording start: offset -102.5, match0 = 102.5, so the
        # 100s assist is outside the recording.
        self._load_dor(duration=500.0)
        self.studio.simple_include_assists.set(True)
        self.studio._on_simple_include_assists()
        rows = [self.studio._dor_kill_list.get(i)
                for i in range(self.studio._dor_kill_list.size())]
        self.assertEqual(len(rows), 3)
        self.assertIn("アシスト", rows[0])
        self.assertIn("録画範囲外", rows[0])
        self.assertIn("録画範囲外 1件", self.studio.dor_scan_status.get())

    def test_kill_click_toggles_exclusion(self):
        self._switch_material("dor")
        self._load_dor()
        self.root.deiconify()
        self.root.update()
        bbox = self.studio._dor_kill_list.bbox(0)
        self.assertIsNotNone(bbox)
        event = SimpleNamespace(x=2, y=bbox[1] + bbox[3] // 2)
        self.studio._on_dor_kill_click(event)
        self.assertEqual(self.studio.dor_flow.excluded_event_ids(), [2])
        self.studio._on_dor_kill_click(event)
        self.assertEqual(self.studio.dor_flow.excluded_event_ids(), [])

    # -- production start / preview -----------------------------------

    def test_simple_dor_start_uses_json_sync_and_exclusion(self):
        self._switch_material("dor")
        self._load_dor()
        self.studio.dor_flow.set_checked(2, False)
        captured = self._start_capturing()
        self.assertEqual(self.warnings, [])
        project = captured["project"]
        self.assertEqual(project["sync_method"], "DOR_JSON")
        self.assertEqual(project["sync"]["video0"], 8.5)
        self.assertNotIn("auto_sync", project)
        self.assertNotIn("clock_ocr", project)
        self.assertEqual(captured["exclude_event_ids"], [2])
        # No same-match / filming confirmation on the dor path.
        self.assertEqual(self.confirm_calls, [])

    def test_simple_dor_without_load_stops_no_ocr_fallback(self):
        self._switch_material("dor")
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertTrue(any("dor.ggの録画とJSON" in msg
                            for _t, msg in self.warnings))

    def test_simple_dor_changed_fields_stop_for_reload(self):
        self._switch_material("dor")
        self._load_dor()
        self.studio.fields["recording"].set(str(self.dir / "other.mp4"))
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertTrue(any("読み込み直して" in msg
                            for _t, msg in self.warnings))

    def test_extreme_offset_confirmation_cancel_then_confirm(self):
        self._switch_material("dor")
        self._load_dor(duration=802.5)  # offset +200s
        self.confirm_answer = False
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertEqual(len(self.confirm_calls), 1)
        self.assertIn("ずれが大きい", self.confirm_calls[0][1])

        self.confirm_answer = True
        captured = self._start_capturing()
        self.assertIn("project", captured)
        self.assertEqual(len(self.confirm_calls), 2)
        # Confirmed once per load: no dialog on the next start.
        captured = self._start_capturing()
        self.assertIn("project", captured)
        self.assertEqual(len(self.confirm_calls), 2)

    def test_preview_project_uses_dor_sync(self):
        self._switch_material("dor")
        self._load_dor()
        self.studio.fields["music"].set(str(self.music))
        project = self.studio._preview_project()
        self.assertIsNotNone(project)
        self.assertEqual(project["sync_method"], "DOR_JSON")
        self.assertNotIn("auto_sync", project)
        self.studio.dor_flow.set_checked(3, False)
        from montage_studio.desktop import kill_exclude_event_ids
        self.assertEqual(
            kill_exclude_event_ids(self.studio._active_kill_flow(), True),
            [3])

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_detailed_capture_forbidden_on_dor_path(self):
        # Dor-only path: select it explicitly (initial is combined).
        self._switch_material("dor")
        self._load_dor()
        studio = self.studio
        studio.edit_mode.set("detailed")
        studio.toggle_edit_mode()
        studio.capture_scope.set("first")
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertTrue(any("3D撮影できません" in msg
                            for _t, msg in self.warnings))
        # Stopped before any filming approval dialog.
        self.assertEqual(self.confirm_calls, [])

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_detailed_hand_edited_anchors_become_manual(self):
        self._switch_material("dor")
        self._load_dor()
        studio = self.studio
        studio.edit_mode.set("detailed")
        studio.toggle_edit_mode()
        values = _values(
            recording=studio.fields["recording"].get(),
            events_json=studio.fields["events_json"].get(),
            **{k: studio.fields[k].get()
               for k in ("match0", "video0", "match1", "video1")})
        state, error = studio._apply_dor_sync(dict(values))
        self.assertEqual((state, error), ("dor", None))
        # Hand-edited anchor: no longer dor-derived.
        studio.fields["match0"].set("1.5")
        state, error = studio._apply_dor_sync(dict(values))
        self.assertEqual((state, error), (None, None))
        # OCR checkbox selected: OCR path, not dor.
        studio.fields["match0"].set("0.000000")
        state, _ = studio._apply_dor_sync(
            dict(values, auto_sync=True))
        self.assertIsNone(state)

    # -- preset restore -------------------------------------------------

    def test_preset_same_session_keeps_dor_state(self):
        self._switch_material("dor")
        self._load_dor()
        values = self.studio._collect_preset_values(str(self.output))
        self.studio._apply_preset_values(values)
        self.assertIsNotNone(self.studio.dor_flow.export)
        self.assertEqual(self.studio.material_source.get(), "dor")
        self.assertFalse(self.studio._preset_manual_ok)

    def test_preset_other_data_clears_dor_manual_equivalent(self):
        self._switch_material("dor")
        self._load_dor()
        values = self.studio._collect_preset_values(str(self.output))
        values["recording"] = str(self.dir / "other.mp4")
        self.studio._apply_preset_values(values)
        self.assertIsNone(self.studio.dor_flow.export)
        self.assertEqual(self.studio.material_source.get(), "dor")
        self.assertTrue(self.studio._preset_manual_ok)
        # Simple start decision: manual-equivalent anchors, no OCR.
        state, error = self.studio._apply_dor_sync(_values())
        self.assertEqual((state, error), ("manual_preset", None))


if __name__ == "__main__":
    unittest.main()
