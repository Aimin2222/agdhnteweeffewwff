"""Tests for kill-time manual add/edit, step 2 (validation only, no GUI).

New test file for DESIGN_KILL_TIME_EDIT.md section 4. Existing
tests/test_montage_*.py files are NOT edited (test-file policy, 2026-12-09).

Covers only the pure-stdlib validation/merge module
montage_studio/manual_events.py, so it runs on any OS without Windows,
FFmpeg, or the scanner:

* a manual add appears in the merged list
* an edit changes the time and keeps original_time
* out-of-range time is rejected
* ordering is preserved (merged list is time-sorted)
* duplicate times are rejected
* manual events carry the source marker and scanner events are unchanged
* a delete (action "delete" by id) removes the manual event

Run from this directory (the killtime-step2 staging root):
    python3 tests/test_montage_kill_time_edit.py
    python3 -m unittest discover -s tests -v
"""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import manual_events
from montage_studio.manual_events import (
    ManualEventError,
    SCHEMA,
    merge_events,
    validate_manual_events,
)

MATCH0 = 60.0
MATCH1 = 300.0


def scanner_events():
    """Normalized scanner events (as project.scan_rows produces)."""
    return [
        {"event_id": 11, "time": 100.0, "killer": "PlayerA",
         "victim": "PlayerB", "assisters": []},
        {"event_id": 42, "time": 128.5, "killer": "PlayerC",
         "victim": "PlayerA", "assisters": ["PlayerD"]},
        {"event_id": 87, "time": 200.0, "killer": "PlayerA",
         "victim": "PlayerE", "assisters": []},
    ]


def payload(*entries):
    return {"schema": SCHEMA, "events": list(entries)}


class TestManualAdd(unittest.TestCase):
    def test_add_appears_in_merged_list(self):
        result = validate_manual_events(
            payload({"id": "m1", "action": "add", "time": 150.0,
                     "killer": "PlayerA", "victim": "PlayerF",
                     "assisters": []}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(scanner_events(), result.entries)
        self.assertEqual([e["time"] for e in merged],
                         [100.0, 128.5, 150.0, 200.0])
        added = [e for e in merged if e.get("source") == "manual"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["killer"], "PlayerA")
        self.assertEqual(added[0]["victim"], "PlayerF")
        self.assertGreaterEqual(added[0]["event_id"], 1_000_000)

    def test_add_assigns_unique_ids_from_one_million(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 150.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 160.0,
                 "killer": "PlayerC", "victim": "PlayerB"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(scanner_events(), result.entries)
        ids = [e["event_id"] for e in merged if e.get("source") == "manual"]
        self.assertEqual(ids, [1_000_000, 1_000_001])
        self.assertEqual(len({e["event_id"] for e in merged}), len(merged))


class TestManualEdit(unittest.TestCase):
    def test_edit_changes_time_and_keeps_original_time(self):
        result = validate_manual_events(
            payload({"id": "m2", "action": "edit", "event_id": 42,
                     "time": 130.0, "original_time": 128.5}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(scanner_events(), result.entries)
        edited = [e for e in merged if e["event_id"] == 42]
        self.assertEqual(len(edited), 1)
        self.assertEqual(edited[0]["time"], 130.0)
        self.assertEqual(edited[0]["source"], "manual_edit")
        self.assertEqual(edited[0]["original_time"], 128.5)
        self.assertEqual(edited[0]["killer"], "PlayerC")
        self.assertEqual(edited[0]["victim"], "PlayerA")

    def test_edit_fills_original_time_when_absent(self):
        result = validate_manual_events(
            payload({"id": "m2", "action": "edit", "event_id": 42,
                     "time": 130.0}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(scanner_events(), result.entries)
        edited = [e for e in merged if e["event_id"] == 42][0]
        self.assertEqual(edited["original_time"], 128.5)

    def test_edit_unknown_event_id_is_rejected_by_merge(self):
        result = validate_manual_events(
            payload({"id": "m2", "action": "edit", "event_id": 999,
                     "time": 130.0}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        with self.assertRaises(ManualEventError):
            merge_events(scanner_events(), result.entries)


class TestTimeRange(unittest.TestCase):
    def test_out_of_range_add_is_rejected(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 45.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 310.0,
                 "killer": "PlayerA", "victim": "PlayerF"}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)
        self.assertEqual(result.entries, [])
        self.assertEqual(len(result.problems), 2)
        self.assertTrue(any("45.0" in p and "outside" in p
                            for p in result.problems))
        self.assertTrue(any("310.0" in p and "outside" in p
                            for p in result.problems))

    def test_out_of_range_edit_is_rejected(self):
        result = validate_manual_events(
            payload({"id": "m2", "action": "edit", "event_id": 42,
                     "time": 30.0}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)
        self.assertEqual(result.entries, [])

    def test_anchor_boundaries_are_accepted(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": MATCH0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": MATCH1,
                 "killer": "PlayerC", "victim": "PlayerB"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)


class TestOrdering(unittest.TestCase):
    def test_merged_list_is_time_sorted(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 250.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 120.0,
                 "killer": "PlayerC", "victim": "PlayerB"},
                {"id": "m3", "action": "add", "time": 180.0,
                 "killer": "PlayerA", "victim": "PlayerE"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        # Validated entries themselves are time-ordered.
        self.assertEqual([e["time"] for e in result.entries],
                         [120.0, 180.0, 250.0])
        merged = merge_events(scanner_events(), result.entries)
        times = [e["time"] for e in merged]
        self.assertEqual(times, sorted(times))
        self.assertEqual(times, [100.0, 120.0, 128.5, 180.0, 200.0, 250.0])


class TestDuplicateTimes(unittest.TestCase):
    def test_duplicate_times_among_manual_events_are_rejected(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 150.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 150.0,
                 "killer": "PlayerC", "victim": "PlayerB"}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)
        self.assertEqual(len(result.entries), 1)
        self.assertEqual(result.entries[0]["id"], "m1")
        self.assertTrue(any("duplicates" in p and "150.0" in p
                            for p in result.problems))

    def test_manual_time_equal_to_scanner_time_is_rejected_by_merge(self):
        result = validate_manual_events(
            payload({"id": "m1", "action": "add", "time": 200.0,
                     "killer": "PlayerA", "victim": "PlayerF"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        with self.assertRaises(ManualEventError):
            merge_events(scanner_events(), result.entries)


class TestSourceMarkerAndScannerUnchanged(unittest.TestCase):
    def test_manual_events_carry_source_and_scanner_events_unchanged(self):
        before = scanner_events()
        snapshot = copy.deepcopy(before)
        result = validate_manual_events(
            payload({"id": "m1", "action": "add", "time": 150.0,
                     "killer": "PlayerA", "victim": "PlayerF"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(before, result.entries)
        # The input scanner list and its dicts are not mutated.
        self.assertEqual(before, snapshot)
        # Scanner events in the merged list carry no source marker.
        scanner_rows = [e for e in merged if e["event_id"] < 1_000_000]
        self.assertEqual(scanner_rows, snapshot)
        self.assertTrue(all("source" not in e for e in scanner_rows))
        # The manual event carries the marker.
        manual = [e for e in merged if e.get("source") == "manual"]
        self.assertEqual(len(manual), 1)


class TestDelete(unittest.TestCase):
    def test_delete_removes_the_manual_event(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 150.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 160.0,
                 "killer": "PlayerC", "victim": "PlayerB"},
                {"id": "m1", "action": "delete"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        merged = merge_events(scanner_events(), result.entries)
        self.assertEqual([e["time"] for e in merged],
                         [100.0, 128.5, 160.0, 200.0])
        self.assertEqual(
            [e for e in merged if e.get("source") == "manual"][0]["time"],
            160.0)

    def test_delete_of_unknown_id_is_rejected(self):
        result = validate_manual_events(
            payload({"id": "m9", "action": "delete"}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)
        self.assertTrue(any("unknown" in p for p in result.problems))


class TestPayloadValidation(unittest.TestCase):
    def test_wrong_schema_is_rejected(self):
        result = validate_manual_events(
            {"schema": "SOMETHING_ELSE", "events": []}, MATCH0, MATCH1)
        self.assertFalse(result.ok)

    def test_bare_list_payload_is_accepted(self):
        result = validate_manual_events(
            [{"id": "m1", "action": "add", "time": 150.0,
              "killer": "PlayerA", "victim": "PlayerF"}],
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)

    def test_json_string_payload_is_accepted(self):
        import json
        text = json.dumps({"schema": SCHEMA, "events": [
            {"id": "m1", "action": "add", "time": 150.0,
             "killer": "PlayerA", "victim": "PlayerF"}]})
        result = validate_manual_events(text, MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)

    def test_bad_action_and_missing_killer_are_rejected(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "warp", "time": 150.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 160.0,
                 "killer": "", "victim": "PlayerB"}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)
        self.assertEqual(len(result.problems), 2)

    def test_non_finite_time_is_rejected(self):
        result = validate_manual_events(
            payload({"id": "m1", "action": "add", "time": float("nan"),
                     "killer": "PlayerA", "victim": "PlayerF"}),
            MATCH0, MATCH1)
        self.assertFalse(result.ok)

    def test_same_pair_within_1_5s_warns(self):
        result = validate_manual_events(
            payload(
                {"id": "m1", "action": "add", "time": 150.0,
                 "killer": "PlayerA", "victim": "PlayerF"},
                {"id": "m2", "action": "add", "time": 151.0,
                 "killer": "PlayerA", "victim": "PlayerF"}),
            MATCH0, MATCH1)
        self.assertTrue(result.ok, result.problems)
        self.assertTrue(any("1.5s" in w for w in result.warnings))


if __name__ == "__main__":
    unittest.main(verbosity=2)
