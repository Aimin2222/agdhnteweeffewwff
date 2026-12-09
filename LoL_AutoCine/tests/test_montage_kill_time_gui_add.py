"""Tests for kill-time manual add, step 3 (GUI add-only, headless core).

New test file for DESIGN_KILL_TIME_EDIT.md section 4. Existing
tests/test_montage_*.py files and the step-2 test file are NOT edited
(test-file policy, 2026-12-09).

Covers only the pure step-3 core montage_studio/manual_add.py, so it runs
on any OS without Windows, tkinter, FFmpeg, or the scanner. The Studio GUI
(desktop.py) gathers field values and calls build_manual_add; the GUI itself
needs a real Windows run (tkinter window, message boxes, file dialogs).

* video time converts to match time through the sync anchors
* anchor boundaries are accepted (inclusive [match0, match1])
* out-of-range video time is rejected with a clear reason, nothing added
* duplicate times are rejected
* non-finite / negative video time is rejected
* bad sync anchors are rejected
* empty killer / victim are rejected; surrounding whitespace is stripped
* the second add gets id "m2" and the list stays time-ordered
* same killer/victim within 1.5s warns (planner would drop the later one)
* the caller's entry list is never mutated
* the manual-events file path is derived beside events_json (or recording)
* the written manual-events file round-trips through validate_manual_events

Run from this directory (the killtime-step3 staging root):
    python3 tests/test_montage_kill_time_gui_add.py
    python3 -m unittest discover -s tests -v
"""

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import manual_add
from montage_studio.manual_add import (
    build_manual_add,
    manual_events_path_for,
)
from montage_studio.manual_events import SCHEMA, validate_manual_events

# Anchors with an exact 1:1 timebase: match = video + 50.
ANCHORS = {"match0": 60.0, "video0": 10.0, "match1": 300.0, "video1": 250.0}
KILLER = "PlayerA"
VICTIM = "敵"


class BuildManualAddTests(unittest.TestCase):
    def test_valid_add_converts_video_to_match(self):
        entries, match_time, warnings = build_manual_add(
            [], 130.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(match_time, 180.0)
        self.assertEqual(warnings, [])
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["id"], "m1")
        self.assertEqual(entry["action"], "add")
        self.assertEqual(entry["time"], 180.0)
        self.assertEqual(entry["killer"], KILLER)
        self.assertEqual(entry["victim"], VICTIM)
        self.assertEqual(entry["assisters"], [])
        self.assertEqual(entry["source"], "manual")

    def test_add_at_anchor_boundaries(self):
        entries, match_time, _ = build_manual_add(
            [], 10.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(match_time, 60.0)
        self.assertEqual(entries[0]["time"], 60.0)
        entries, match_time, _ = build_manual_add(
            [], 250.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(match_time, 300.0)
        self.assertEqual(entries[0]["time"], 300.0)

    def test_video_time_out_of_range(self):
        # video 5 -> match 55 (below match0 60); video 260 -> match 310.
        for bad_video in (5.0, 260.0):
            with self.assertRaises(ValueError) as ctx:
                build_manual_add([], bad_video, ANCHORS, KILLER, VICTIM)
            self.assertIn("outside", str(ctx.exception))

    def test_duplicate_time_rejected(self):
        entries, _, _ = build_manual_add([], 130.0, ANCHORS, KILLER, VICTIM)
        with self.assertRaises(ValueError) as ctx:
            build_manual_add(entries, 130.0, ANCHORS, KILLER, "PlayerB")
        self.assertIn("duplicates", str(ctx.exception))
        # The first list is unchanged by the failed second add.
        self.assertEqual(len(entries), 1)

    def test_nonfinite_and_negative_video_time(self):
        for bad_video in (math.nan, math.inf, -math.inf, -1.0):
            with self.assertRaises(ValueError):
                build_manual_add([], bad_video, ANCHORS, KILLER, VICTIM)

    def test_bad_anchors(self):
        # Anchors less than 5 match-seconds apart.
        too_close = dict(ANCHORS, match1=63.0)
        with self.assertRaises(ValueError) as ctx:
            build_manual_add([], 130.0, too_close, KILLER, VICTIM)
        self.assertIn("同期アンカーが不正です", str(ctx.exception))
        # Clock drift beyond 0.5%.
        drifted = dict(ANCHORS, video1=200.0)
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, drifted, KILLER, VICTIM)
        # Non-numeric anchor.
        non_numeric = dict(ANCHORS, match0="abc")
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, non_numeric, KILLER, VICTIM)
        # Missing anchor key.
        missing = {k: v for k, v in ANCHORS.items() if k != "match1"}
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, missing, KILLER, VICTIM)

    def test_empty_killer_or_victim(self):
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, ANCHORS, "", VICTIM)
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, ANCHORS, "   ", VICTIM)
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, ANCHORS, KILLER, "")
        with self.assertRaises(ValueError):
            build_manual_add([], 130.0, ANCHORS, KILLER, "   ")

    def test_killer_victim_whitespace_stripped(self):
        entries, _, _ = build_manual_add(
            [], 130.0, ANCHORS, "  PlayerA  ", "  PlayerB  ")
        self.assertEqual(entries[0]["killer"], "PlayerA")
        self.assertEqual(entries[0]["victim"], "PlayerB")

    def test_second_add_gets_m2_and_stays_ordered(self):
        entries, _, _ = build_manual_add([], 200.0, ANCHORS, KILLER, VICTIM)
        entries, _, _ = build_manual_add(entries, 100.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual([e["id"] for e in entries], ["m2", "m1"])
        self.assertEqual([e["time"] for e in entries], [150.0, 250.0])

    def test_same_pair_within_1_5s_warns(self):
        entries, _, warnings = build_manual_add(
            [], 130.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(warnings, [])
        entries, _, warnings = build_manual_add(
            entries, 131.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(len(entries), 2)
        self.assertTrue(any("1.5s" in w for w in warnings))

    def test_existing_entries_not_mutated(self):
        entries, _, _ = build_manual_add([], 130.0, ANCHORS, KILLER, VICTIM)
        snapshot = [dict(e) for e in entries]
        build_manual_add(entries, 200.0, ANCHORS, KILLER, VICTIM)
        self.assertEqual(entries, snapshot)


class NextManualIdTests(unittest.TestCase):
    def test_next_manual_id(self):
        self.assertEqual(manual_add._next_manual_id([]), "m1")
        self.assertEqual(manual_add._next_manual_id(None), "m1")
        self.assertEqual(
            manual_add._next_manual_id([{"id": "m3"}]), "m4")
        self.assertEqual(
            manual_add._next_manual_id([{"id": "other"}, {"id": "m2"}]),
            "m3")


class ManualEventsPathTests(unittest.TestCase):
    def test_path_beside_events_json(self):
        self.assertEqual(
            manual_events_path_for("C:/x/events.json", "C:/x/rec.mp4"),
            "C:/x/events_manual.json")
        self.assertEqual(
            manual_events_path_for("events.json", ""), "events_manual.json")

    def test_path_beside_recording_when_no_events_json(self):
        self.assertEqual(
            manual_events_path_for("", "C:/x/rec.mp4"),
            os.path.join("C:/x", "manual_events.json"))
        self.assertEqual(
            manual_events_path_for("   ", "rec.mp4"), "manual_events.json")

    def test_path_none_when_nothing_registered(self):
        self.assertIsNone(manual_events_path_for("", ""))
        self.assertIsNone(manual_events_path_for(None, None))


class FileRoundTripTests(unittest.TestCase):
    def test_written_file_round_trips(self):
        entries, _, _ = build_manual_add([], 130.0, ANCHORS, KILLER, VICTIM)
        entries, _, _ = build_manual_add(entries, 200.0, ANCHORS, KILLER, "PlayerB")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events_manual.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"schema": SCHEMA, "events": entries},
                          f, ensure_ascii=False, indent=2)
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        self.assertEqual(payload["schema"], SCHEMA)
        result = validate_manual_events(
            payload, ANCHORS["match0"], ANCHORS["match1"])
        self.assertTrue(result.ok, result.problems)
        self.assertEqual([e["id"] for e in result.entries], ["m1", "m2"])
        self.assertEqual([e["time"] for e in result.entries], [180.0, 250.0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
