"""Tests for kill-time manual edit/delete, step 4 (event list, headless core).

New test file for DESIGN_KILL_TIME_EDIT.md section 4. Existing
tests/test_montage_*.py files, the step-2 test file and the step-3 test file
are NOT edited (test-file policy, 2026-12-09).

Covers only the pure step-4 core montage_studio/manual_edit.py, so it runs
on any OS without Windows, tkinter, FFmpeg, or the scanner. The Studio GUI
(desktop.py) gathers field values and calls these functions; the GUI itself
(the Treeview list, the edit dialogs, the message boxes) needs a real
Windows run (tkinter window, file dialogs).

* event-list display data (video + match time, killer, victim, kind/source,
  notes, stale-entry flag)
* edit of a saved manual add (time/killer/victim change, same id, source
  stays "manual", list stays time-ordered, note kept/changed/cleared)
* edit of a scanner correction (time only; names stay with the scanner event)
* scanner correction create/replace (same event_id reuses its stable id;
  original_time left for step-5 merge to fill)
* delete of a saved manual add / of a scanner correction (entry removed,
  note dropped with it)
* edit/delete of a saved event loaded from a JSON file (round-trip)
* notes live outside the entries (a "notes" key inside an entry is dropped
  by validation -- the reason notes use the top-level "notes" field)
* invalid edits are rejected with a clear reason and the list is unchanged
* a stale sibling entry blocks edits until it is deleted (delete needs no
  validation, so recovery is always possible)

Run from this directory (the killtime-step4 staging root):
    python3 tests/test_montage_kill_time_gui_edit.py
    python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.manual_add import build_manual_add
from montage_studio.manual_edit import (
    KIND_ADD,
    KIND_EDIT,
    NOTE_MAX_CHARS,
    apply_manual_delete,
    build_manual_edit,
    build_scanner_edit,
    list_rows,
    load_manual_file,
    save_manual_file,
)
from montage_studio.manual_events import (
    SCHEMA,
    merge_events,
    validate_manual_events,
)

# Anchors with an exact 1:1 timebase: match = video + 50.
ANCHORS = {"match0": 60.0, "video0": 10.0, "match1": 300.0, "video1": 250.0}
KILLER = "PlayerA"
VICTIM = "敵"


def two_adds():
    """Two validated manual adds: m1 at match 180 (video 130), m2 at 250."""
    entries, _, _ = build_manual_add([], 130.0, ANCHORS, KILLER, VICTIM)
    entries, _, _ = build_manual_add(entries, 200.0, ANCHORS, KILLER, "PlayerB")
    return entries


class ListRowsTests(unittest.TestCase):
    def test_rows_show_video_and_match_time(self):
        rows = list_rows(two_adds(), {}, ANCHORS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["video_time"], 130.0)
        self.assertEqual(rows[0]["match_time"], 180.0)
        self.assertEqual(rows[0]["killer"], KILLER)
        self.assertEqual(rows[0]["victim"], VICTIM)
        self.assertEqual(rows[0]["kind"], KIND_ADD)
        self.assertEqual(rows[0]["source"], "manual")
        self.assertEqual(rows[0]["note"], "")
        self.assertFalse(rows[0]["out_of_range"])

    def test_rows_without_anchors_show_no_video_time(self):
        rows = list_rows(two_adds(), {}, None)
        self.assertEqual(rows[0]["video_time"], None)
        self.assertEqual(rows[0]["match_time"], 180.0)
        rows = list_rows(two_adds(), {}, {"match0": "abc"})
        self.assertEqual(rows[0]["video_time"], None)

    def test_edit_row_shows_event_id_and_no_names(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        rows = list_rows(entries, {}, ANCHORS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], KIND_EDIT)
        self.assertEqual(rows[0]["source"], "manual_edit")
        self.assertEqual(rows[0]["event_id"], 42)
        self.assertIsNone(rows[0]["killer"])
        self.assertIsNone(rows[0]["victim"])
        self.assertEqual(rows[0]["video_time"], 130.0)

    def test_notes_are_attached_by_id(self):
        rows = list_rows(two_adds(), {"m1": "見逃しキル", "m2": ""}, ANCHORS)
        self.assertEqual(rows[0]["note"], "見逃しキル")
        self.assertEqual(rows[1]["note"], "")

    def test_out_of_range_row_is_flagged(self):
        # Re-anchored narrower: match 180 is now outside [200, 300].
        narrow = dict(ANCHORS, match0=200.0, video0=150.0)
        rows = list_rows(two_adds(), {}, narrow)
        self.assertTrue(rows[0]["out_of_range"])
        self.assertIsNone(rows[0]["video_time"])
        self.assertFalse(rows[1]["out_of_range"])
        self.assertEqual(rows[1]["video_time"], 200.0)


class BuildManualEditTests(unittest.TestCase):
    def test_edit_add_changes_time_killer_victim_keeps_id(self):
        entries = two_adds()
        new_entries, notes_update, match_time, warnings = build_manual_edit(
            entries, "m1", 140.0, ANCHORS, killer="PlayerC", victim="PlayerD",
            note="修正メモ")
        self.assertEqual(match_time, 190.0)
        self.assertEqual(warnings, [])
        self.assertEqual([e["id"] for e in new_entries], ["m1", "m2"])
        edited = new_entries[0]
        self.assertEqual(edited["action"], "add")
        self.assertEqual(edited["source"], "manual")
        self.assertEqual(edited["time"], 190.0)
        self.assertEqual(edited["killer"], "PlayerC")
        self.assertEqual(edited["victim"], "PlayerD")
        self.assertEqual(notes_update, ("m1", "修正メモ"))
        # The original list is unchanged.
        self.assertEqual(entries[0]["time"], 180.0)
        self.assertEqual(entries[0]["killer"], KILLER)

    def test_edit_reorders_the_list(self):
        entries = two_adds()
        new_entries, _, match_time, _ = build_manual_edit(
            entries, "m1", 220.0, ANCHORS, killer=KILLER, victim=VICTIM)
        self.assertEqual(match_time, 270.0)
        self.assertEqual([e["id"] for e in new_entries], ["m2", "m1"])
        self.assertEqual([e["time"] for e in new_entries], [250.0, 270.0])

    def test_edit_note_none_keeps_note(self):
        entries = two_adds()
        _, notes_update, _, _ = build_manual_edit(
            entries, "m1", 140.0, ANCHORS, killer=KILLER, victim=VICTIM,
            note=None)
        self.assertIsNone(notes_update)

    def test_edit_note_empty_clears_note(self):
        entries = two_adds()
        _, notes_update, _, _ = build_manual_edit(
            entries, "m1", 140.0, ANCHORS, killer=KILLER, victim=VICTIM,
            note="   ")
        self.assertEqual(notes_update, ("m1", ""))

    def test_edit_of_scanner_correction_changes_time_only(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        new_entries, _, match_time, _ = build_manual_edit(
            entries, entries[0]["id"], 150.0, ANCHORS,
            killer="ignored", victim="ignored", note="訂正メモ")
        self.assertEqual(match_time, 200.0)
        edited = new_entries[0]
        self.assertEqual(edited["action"], "edit")
        self.assertEqual(edited["event_id"], 42)
        self.assertEqual(edited["source"], "manual_edit")
        self.assertEqual(edited["time"], 200.0)
        self.assertNotIn("killer", edited)
        self.assertNotIn("victim", edited)

    def test_edit_unknown_id_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m99", 140.0, ANCHORS,
                              killer=KILLER, victim=VICTIM)
        self.assertIn("m99", str(ctx.exception))
        self.assertEqual(entries, two_adds())

    def test_edit_out_of_range_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m1", 5.0, ANCHORS,
                              killer=KILLER, victim=VICTIM)
        self.assertIn("outside", str(ctx.exception))
        self.assertEqual(entries, two_adds())

    def test_edit_duplicate_time_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m1", 200.0, ANCHORS,
                              killer=KILLER, victim=VICTIM)
        self.assertIn("duplicates", str(ctx.exception))
        self.assertEqual(entries, two_adds())

    def test_edit_empty_killer_or_victim_rejected(self):
        entries = two_adds()
        for killer, victim in (("", VICTIM), ("   ", VICTIM),
                               (KILLER, ""), (KILLER, "  ")):
            with self.assertRaises(ValueError):
                build_manual_edit(entries, "m1", 140.0, ANCHORS,
                                  killer=killer, victim=victim)
        self.assertEqual(entries, two_adds())

    def test_edit_too_long_note_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m1", 140.0, ANCHORS,
                              killer=KILLER, victim=VICTIM,
                              note="x" * (NOTE_MAX_CHARS + 1))
        self.assertIn(str(NOTE_MAX_CHARS), str(ctx.exception))

    def test_edit_bad_anchors_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m1", 140.0,
                              dict(ANCHORS, match1=63.0),
                              killer=KILLER, victim=VICTIM)
        self.assertIn("同期アンカーが不正です", str(ctx.exception))


class BuildScannerEditTests(unittest.TestCase):
    def test_create_scanner_edit(self):
        entries, notes_update, match_time, warnings = build_scanner_edit(
            [], 42, 130.0, ANCHORS, note="5秒ずれてた")
        self.assertEqual(match_time, 180.0)
        self.assertEqual(warnings, [])
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["action"], "edit")
        self.assertEqual(entry["event_id"], 42)
        self.assertEqual(entry["time"], 180.0)
        self.assertEqual(entry["source"], "manual_edit")
        self.assertIsNone(entry["original_time"])
        self.assertEqual(notes_update, (entry["id"], "5秒ずれてた"))

    def test_replace_scanner_edit_reuses_id(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        first_id = entries[0]["id"]
        entries, _, match_time, _ = build_scanner_edit(
            entries, 42, 150.0, ANCHORS)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["id"], first_id)
        self.assertEqual(entries[0]["time"], 200.0)
        self.assertEqual(match_time, 200.0)

    def test_scanner_edits_for_two_events(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        entries, _, _, _ = build_scanner_edit(entries, 7, 200.0, ANCHORS)
        self.assertEqual([e["event_id"] for e in entries], [42, 7])
        self.assertEqual([e["id"] for e in entries], ["m1", "m2"])

    def test_scanner_edit_bad_event_id_rejected(self):
        for bad_id in (-1, "42", 1.5, None):
            with self.assertRaises(ValueError):
                build_scanner_edit([], bad_id, 130.0, ANCHORS)

    def test_scanner_edit_out_of_range_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            build_scanner_edit([], 42, 5.0, ANCHORS)
        self.assertIn("outside", str(ctx.exception))

    def test_scanner_edit_duplicate_time_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            build_scanner_edit(entries, 42, 130.0, ANCHORS)
        self.assertIn("duplicates", str(ctx.exception))


class ApplyManualDeleteTests(unittest.TestCase):
    def test_delete_saved_add(self):
        entries = two_adds()
        remaining = apply_manual_delete(entries, "m1")
        self.assertEqual([e["id"] for e in remaining], ["m2"])
        self.assertEqual(entries, two_adds())

    def test_delete_scanner_correction(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        remaining = apply_manual_delete(entries, entries[0]["id"])
        self.assertEqual(remaining, [])

    def test_delete_unknown_id_rejected(self):
        entries = two_adds()
        with self.assertRaises(ValueError) as ctx:
            apply_manual_delete(entries, "m99")
        self.assertIn("m99", str(ctx.exception))
        self.assertEqual(entries, two_adds())

    def test_delete_needs_no_validation(self):
        # A stale (out-of-range after re-anchoring) entry can still be
        # deleted, so a bad sibling never bricks the list.
        stale = [{"id": "m1", "action": "add", "time": 9999.0,
                  "killer": KILLER, "victim": VICTIM, "assisters": [],
                  "source": "manual"}]
        self.assertEqual(apply_manual_delete(stale, "m1"), [])


class StaleSiblingTests(unittest.TestCase):
    def test_stale_sibling_blocks_edit_until_deleted(self):
        entries = two_adds()
        # Simulate re-anchoring: m1 (match 180) is now out of range.
        narrow = dict(ANCHORS, match0=200.0, video0=150.0)
        with self.assertRaises(ValueError) as ctx:
            build_manual_edit(entries, "m2", 210.0, narrow,
                              killer=KILLER, victim="PlayerB")
        self.assertIn("m1", str(ctx.exception))
        # Delete the stale entry (no validation needed), then edit works.
        remaining = apply_manual_delete(entries, "m1")
        new_entries, _, match_time, _ = build_manual_edit(
            remaining, "m2", 210.0, narrow, killer=KILLER, victim="PlayerB")
        self.assertEqual(match_time, 260.0)
        self.assertEqual(len(new_entries), 1)


class LoadSaveTests(unittest.TestCase):
    def _write(self, tmp, payload):
        path = os.path.join(tmp, "events_manual.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return path

    def test_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                load_manual_file(os.path.join(tmp, "nope.json"))

    def test_save_load_round_trip_with_notes(self):
        entries = two_adds()
        notes = {"m1": "見逃しキル", "m2": "  前後カット  "}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, entries, notes)
            loaded_entries, loaded_notes = load_manual_file(path)
        self.assertEqual(loaded_entries, entries)
        self.assertEqual(loaded_notes, {"m1": "見逃しキル", "m2": "前後カット"})

    def test_save_omits_notes_key_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, two_adds(), {})
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        self.assertNotIn("notes", payload)
        self.assertEqual(payload["schema"], SCHEMA)

    def test_load_file_without_notes_key(self):
        entries = two_adds()
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, {"schema": SCHEMA, "events": entries})
            loaded_entries, loaded_notes = load_manual_file(path)
        self.assertEqual(loaded_entries, entries)
        self.assertEqual(loaded_notes, {})

    def test_load_scanner_edit_round_trip(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        notes = {entries[0]["id"]: "訂正メモ"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, entries, notes)
            loaded_entries, loaded_notes = load_manual_file(path)
        self.assertEqual(loaded_entries[0]["action"], "edit")
        self.assertEqual(loaded_entries[0]["event_id"], 42)
        self.assertIsNone(loaded_entries[0]["original_time"])
        self.assertEqual(loaded_notes, notes)

    def test_load_applies_delete_and_drops_it(self):
        entries = two_adds()
        payload = {"schema": SCHEMA, "events": entries + [
            {"id": "m1", "action": "delete"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, payload)
            loaded_entries, _ = load_manual_file(path)
        self.assertEqual([e["id"] for e in loaded_entries], ["m2"])

    def test_load_delete_of_unknown_id_rejected(self):
        payload = {"schema": SCHEMA, "events": [
            {"id": "m9", "action": "delete"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, payload)
            with self.assertRaises(ValueError) as ctx:
                load_manual_file(path)
        self.assertIn("m9", str(ctx.exception))

    def test_load_bad_json_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{not json")
            with self.assertRaises(ValueError):
                load_manual_file(path)

    def test_load_wrong_schema_rejected(self):
        payload = {"schema": "SOMETHING_ELSE", "events": []}
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, payload)
            with self.assertRaises(ValueError) as ctx:
                load_manual_file(path)
        self.assertIn(SCHEMA, str(ctx.exception))

    def test_load_duplicate_ids_or_times_rejected(self):
        entries = two_adds()
        dup_id = {"schema": SCHEMA, "events": entries + [dict(entries[0])]}
        dup_time = {"schema": SCHEMA, "events": entries + [
            {"id": "m3", "action": "add", "time": 180.0,
             "killer": "X", "victim": "Y", "assisters": []}]}
        with tempfile.TemporaryDirectory() as tmp:
            for payload in (dup_id, dup_time):
                path = self._write(tmp, payload)
                with self.assertRaises(ValueError):
                    load_manual_file(path)

    def test_load_notes_cleaned(self):
        entries = two_adds()
        payload = {"schema": SCHEMA, "events": entries,
                   "notes": {"m1": "  メモ  ", "m2": 123, "m9": "orphan",
                             "": "empty key", 5: "non-string key"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, payload)
            _, loaded_notes = load_manual_file(path)
        self.assertEqual(loaded_notes, {"m1": "メモ"})

    def test_note_inside_entry_is_dropped_by_validation(self):
        # The design reason notes live OUTSIDE the entries: step-2
        # validate_manual_events strips unknown fields.
        payload = {"schema": SCHEMA, "events": [
            {"id": "m1", "action": "add", "time": 180.0, "killer": KILLER,
             "victim": VICTIM, "assisters": [], "notes": "would be lost"}]}
        result = validate_manual_events(
            payload, ANCHORS["match0"], ANCHORS["match1"])
        self.assertTrue(result.ok, result.problems)
        self.assertNotIn("notes", result.entries[0])


class SessionRoundTripTests(unittest.TestCase):
    def test_edit_and_delete_of_saved_event(self):
        # Full session: save -> load in a "new session" -> edit -> save ->
        # load -> delete -> save -> load. The file is the persistence.
        entries = two_adds()
        notes = {"m1": "見逃しキル"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, entries, notes)
            # New session: load, edit m1 (time + note), save.
            loaded, loaded_notes = load_manual_file(path)
            edited, notes_update, _, _ = build_manual_edit(
                loaded, "m1", 140.0, ANCHORS, killer="PlayerC",
                victim="PlayerD", note="修正メモ")
            if notes_update is not None:
                ident, text = notes_update
                if text:
                    loaded_notes[ident] = text
                else:
                    loaded_notes.pop(ident, None)
            save_manual_file(path, edited, loaded_notes)
            # Another session: load, check the edit + note survived.
            reloaded, reloaded_notes = load_manual_file(path)
            self.assertEqual(reloaded[0]["id"], "m1")
            self.assertEqual(reloaded[0]["time"], 190.0)
            self.assertEqual(reloaded[0]["killer"], "PlayerC")
            self.assertEqual(reloaded_notes, {"m1": "修正メモ"})
            # Delete m1, save, load: it is gone, and so is its note.
            remaining = apply_manual_delete(reloaded, "m1")
            reloaded_notes.pop("m1", None)
            save_manual_file(path, remaining, reloaded_notes)
            final, final_notes = load_manual_file(path)
            self.assertEqual([e["id"] for e in final], ["m2"])
            self.assertEqual(final_notes, {})

    def test_scanner_edit_survives_round_trip_and_reverts_on_delete(self):
        entries, _, _, _ = build_scanner_edit([], 42, 130.0, ANCHORS)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, entries, {})
            loaded, _ = load_manual_file(path)
            self.assertEqual(loaded[0]["action"], "edit")
            remaining = apply_manual_delete(loaded, loaded[0]["id"])
            save_manual_file(path, remaining, {})
            final, _ = load_manual_file(path)
        self.assertEqual(final, [])


class MergeCompatibilityTests(unittest.TestCase):
    """The step-4 saved file must still merge with step-2 merge_events
    (the step-5 integration point: prepare() after scan_rows)."""

    SCANNER = [{"event_id": 42, "time": 170.0, "killer": "PlayerA",
                "victim": "PlayerB", "assisters": []},
               {"event_id": 7, "time": 240.0, "killer": "PlayerC",
                "victim": "PlayerD", "assisters": []}]

    def test_saved_add_and_edit_merge(self):
        entries = two_adds()
        entries, _, _, _ = build_scanner_edit(entries, 42, 110.0, ANCHORS)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            save_manual_file(path, entries, {"m1": "メモ"})
            loaded, _ = load_manual_file(path)
        merged = merge_events(self.SCANNER, loaded)
        by_id = {row["event_id"]: row for row in merged}
        # Scanner event 42 corrected: match 170 -> 160 (video 110).
        self.assertEqual(by_id[42]["time"], 160.0)
        self.assertEqual(by_id[42]["source"], "manual_edit")
        self.assertEqual(by_id[42]["original_time"], 170.0)
        # Manual adds got 1_000_000+ ids.
        manual = [r for r in merged if r.get("source") == "manual"]
        self.assertEqual(len(manual), 2)
        self.assertTrue(all(r["event_id"] >= 1_000_000 for r in manual))
        self.assertEqual([r["time"] for r in merged], [160.0, 180.0, 240.0, 250.0])

    def test_scanner_edit_with_changed_time_merges(self):
        entries, _, _, _ = build_scanner_edit([], 42, 100.0, ANCHORS)
        merged = merge_events(self.SCANNER, entries)
        by_id = {row["event_id"]: row for row in merged}
        self.assertEqual(by_id[42]["time"], 150.0)
        self.assertEqual(by_id[42]["original_time"], 170.0)
        self.assertEqual(by_id[7]["time"], 240.0)
        self.assertNotIn("source", by_id[7])

    def test_delete_of_scanner_edit_reverts_at_merge(self):
        entries, _, _, _ = build_scanner_edit([], 42, 100.0, ANCHORS)
        remaining = apply_manual_delete(entries, entries[0]["id"])
        merged = merge_events(self.SCANNER, remaining)
        by_id = {row["event_id"]: row for row in merged}
        self.assertEqual(by_id[42]["time"], 170.0)
        self.assertNotIn("source", by_id[42])


if __name__ == "__main__":
    unittest.main(verbosity=2)
