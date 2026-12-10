"""Tests for combined dor+replay same-match verification (step 0).

Synthetic fixtures only; no real player names.  Run from staging root:
    python3 tests/test_montage_combined_flow.py
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio.combined_flow import (
    CombinedState, build_combined_export, compare_events,
    compare_rosters, combined_export_path, verify_same_match,
    write_combined_export)
from montage_studio.dor_flow import DorFlow
from montage_studio.planner import PlanError
from montage_studio.replay_flow import ReplayFlow

ORDER = [("Aki", "001", "Ahri"), ("Ben", "002", "Brand"),
         ("Cho", "003", "Corki"), ("Dan", "004", "Darius"),
         ("Eli", "005", "Ezreal")]
CHAOS = [("Fay", "006", "Fiora"), ("Gil", "007", "Garen"),
         ("Hal", "008", "Hecarim"), ("Ivy", "009", "Irelia"),
         ("Jay", "010", "Jax")]


def players(team_rows, team, slot0):
    return [Player(slot0 + i, name, f"{name}#{tag}", name, champ, team,
                   f"game_character_displayname_{champ}", champ)
            for i, (name, tag, champ) in enumerate(team_rows)]


def roster():
    return players(ORDER, "ORDER", 0) + players(CHAOS, "CHAOS", 5)


def dor_events():
    return [
        {"event_id": 1, "time": 100.0, "killer": "Ben",
         "victim": "Fay", "assisters": ["Aki"]},
        {"event_id": 2, "time": 200.0, "killer": "Aki",
         "victim": "Fay", "assisters": ["Ben"]},
        {"event_id": 3, "time": 205.0, "killer": "Aki",
         "victim": "Gil", "assisters": []},
    ]


def scan(events=None, length=610.0, complete=True):
    rows = events if events is not None else dor_events()
    return ScanResult(total_events=len(rows), kills=[], length=length,
                      complete=complete, events=rows)


def dor_flow(tmp):
    flow = DorFlow()
    flow.players = roster()
    flow.selected = flow.players[0]
    flow.events = dor_events()
    flow.export = {"schema": "AC_MONTAGE_EVENT_EXPORT_V1"}
    flow.recording_path = str(Path(tmp) / "match.mp4")
    flow.total_events_path = str(Path(tmp) / "TotalEvents.json")
    flow.clip_events_path = str(Path(tmp) / "ClipEvents.json")
    flow.game_length = 600.0
    flow.full_clip_end = 602.5
    flow.offset = 8.5
    return flow


class RosterTests(unittest.TestCase):
    def test_exact_roster_maps_all_ten(self):
        report = compare_rosters(roster(), roster())
        self.assertTrue(report.ok)
        self.assertEqual(len(report.mapping), 10)

    def test_name_only_match_never_passes(self):
        replay = roster()
        replay[0] = Player(0, "Aki", "Aki#999", "Aki", "Ahri", "ORDER")
        report = compare_rosters(roster(), replay)
        self.assertFalse(report.ok)
        self.assertEqual(report.mapping, {})

    def test_team_and_champion_mismatch_fail(self):
        replay = roster()
        replay[0] = Player(0, "Aki", "Aki#001", "Aki", "Ahri", "CHAOS")
        self.assertFalse(compare_rosters(roster(), replay).ok)
        replay = roster()
        replay[0] = Player(0, "Aki", "Aki#001", "Aki", "Zed", "ORDER",
                           "game_character_displayname_Zed", "Zed")
        self.assertFalse(compare_rosters(roster(), replay).ok)

    def test_champion_display_name_variants_match(self):
        replay = roster()
        replay[0] = Player(0, "Aki", "Aki#001", "Aki", "アーリ", "ORDER",
                           "game_character_displayname_Ahri", "Ahri")
        self.assertTrue(compare_rosters(roster(), replay).ok)

    def test_not_ten_players_fail(self):
        self.assertFalse(compare_rosters(roster()[:9], roster()).ok)


class EventTests(unittest.TestCase):
    def test_exact_match_dor_canonical(self):
        report = compare_events(dor_events(), dor_events(),
                                dor_game_end=600.0, full_clip_end=602.5,
                                scan_length=610.0)
        self.assertTrue(report.exact)
        self.assertEqual(report.canonical, "dor")
        self.assertEqual(report.max_time_diff, 0.0)
        self.assertIn("試合長差", report.summary())

    def test_assist_diff_only_scan_canonical(self):
        events = dor_events()
        events[1]["assisters"] = []
        report = compare_events(dor_events(), events)
        self.assertTrue(report.minor)
        self.assertEqual(report.canonical, "scan")
        self.assertEqual(report.assist_diff_ids, [2])

    def test_small_time_diff_scan_canonical(self):
        events = dor_events()
        events[0]["time"] += 0.01  # within one 60fps frame
        report = compare_events(dor_events(), events)
        self.assertEqual(report.canonical, "scan")
        self.assertAlmostEqual(report.max_time_diff, 0.01)

    def test_large_time_diff_stops(self):
        # Measured branch (2026-12-11 PC test): time diffs up to and
        # including 0.5s are the same match; beyond that it stops.
        events = dor_events()
        events[0]["time"] += 0.51
        report = compare_events(dor_events(), events)
        self.assertIsNone(report.canonical)
        self.assertIn("時刻差が大きい", report.summary())

    def test_count_order_killer_victim_mismatch_stop(self):
        self.assertIsNone(compare_events(
            dor_events(), dor_events()[:2]).canonical)
        reordered = [dor_events()[1], dor_events()[0], dor_events()[2]]
        self.assertIsNone(compare_events(dor_events(), reordered).canonical)
        events = dor_events()
        events[0]["killer"] = "Cho"
        self.assertIsNone(compare_events(dor_events(), events).canonical)
        events = dor_events()
        events[0]["victim"] = "Gil"
        self.assertIsNone(compare_events(dor_events(), events).canonical)

    def test_bad_rows_raise(self):
        with self.assertRaises(PlanError):
            compare_events([{"event_id": "x"}], dor_events())


class CombinedExportTests(unittest.TestCase):
    def test_exact_export_uses_dor_events_scan_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = dor_flow(tmp)
            result = scan()
            report = verify_same_match(flow, roster(), result)
            self.assertTrue(report.ok)
            export = build_combined_export(flow, result, report)
            self.assertEqual(export["length"], 610.0)
            self.assertEqual(export["canonical_events"], "dor")
            self.assertEqual(export["events"], dor_events())
            self.assertNotIn("puuid", str(export).lower())
            dest = combined_export_path(flow.recording_path)
            self.assertEqual(dest.name, "match.combined-events.json")
            written = write_combined_export(export, dest)
            self.assertTrue(Path(written).is_file())

    def test_minor_export_uses_scan_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = dor_flow(tmp)
            events = dor_events()
            events[1]["assisters"] = []
            result = scan(events)
            report = verify_same_match(flow, roster(), result)
            export = build_combined_export(flow, result, report)
            self.assertEqual(export["canonical_events"], "scan")
            self.assertEqual(export["events"][1]["assisters"], [])

    def test_incomplete_scan_never_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = dor_flow(tmp)
            report = verify_same_match(flow, roster(),
                                       scan(complete=False))
            self.assertFalse(report.ok)
            with self.assertRaises(PlanError):
                build_combined_export(flow, scan(complete=False), report)

    def test_capture_gate_requires_current_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = dor_flow(tmp)
            replay = ReplayFlow()
            replay.rofl_path = str(Path(tmp) / "match.rofl")
            replay.players = roster()
            replay.selected = replay.players[0]
            replay.scan_result = scan()
            state = CombinedState()
            with self.assertRaises(PlanError):
                state.ensure_capture_allowed("first", flow, replay)
            report = verify_same_match(flow, roster(), replay.scan_result)
            export = build_combined_export(flow, replay.scan_result, report)
            dest = write_combined_export(
                export, combined_export_path(flow.recording_path))
            from montage_studio.combined_flow import combined_fingerprint
            state.store(report, export, str(dest),
                        combined_fingerprint(flow, replay, str(dest)))
            state.ensure_capture_allowed("first", flow, replay)
            with self.assertRaises(PlanError):
                state.ensure_capture_allowed("off", flow, replay)
            replay.selected = replay.players[1]  # target changed
            with self.assertRaises(PlanError):
                state.ensure_capture_allowed("first", flow, replay)


if __name__ == "__main__":
    unittest.main()
