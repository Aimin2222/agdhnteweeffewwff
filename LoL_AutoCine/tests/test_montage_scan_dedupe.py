"""Scan-event duplication regression (synthetic data only).

Measured 2026-12-11 on the real machine: the same match scanned as
33 kills once and exactly 66 the next time, so same-match
verification against dor.gg (30 kills) failed with "too few matching
kills".  Seeking back and replaying regenerates the same events
under new EventIDs; EventID-only dedupe in the scanner missed the
copies, and the normalized event set (used for verification and the
saved scan export) was never content-deduped even though the kill
list was.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.scanner import dedupe_normalized_events, scan_kills
from montage_studio.replay_flow import load_saved_scan, write_events_json


def normalized_kills(count=33):
    """33 distinct kills, 30s apart, rotating synthetic players."""
    events = []
    for i in range(count):
        events.append({
            "event_id": 2 + i * 2,
            "time": 100.0 + i * 30.0,
            "killer": f"Player{i % 5}",
            "victim": f"Opponent{i % 5}",
            "assisters": [f"Helper{i % 3}"],
        })
    return events


def doubled(events):
    """The same kills again under fresh EventIDs (regenerated)."""
    copies = []
    for i, e in enumerate(events):
        copy = dict(e)
        copy["event_id"] = 1000 + i
        copy["assisters"] = list(e["assisters"]) + ["LateHelper"]
        copies.append(copy)
    return events + copies


class DedupeNormalizedTests(unittest.TestCase):
    def test_66_doubled_events_collapse_to_33(self):
        deduped, removed = dedupe_normalized_events(
            doubled(normalized_kills()))
        self.assertEqual(len(deduped), 33)
        self.assertEqual(removed, 33)
        # First copy kept, assister lists merged.
        self.assertEqual(deduped[0]["event_id"], 2)
        self.assertIn("LateHelper", deduped[0]["assisters"])

    def test_same_pair_kill_after_window_is_kept(self):
        events = [
            {"event_id": 1, "time": 100.0, "killer": "A",
             "victim": "B", "assisters": []},
            {"event_id": 2, "time": 140.0, "killer": "A",
             "victim": "B", "assisters": []},
        ]
        deduped, removed = dedupe_normalized_events(events)
        self.assertEqual(len(deduped), 2)
        self.assertEqual(removed, 0)

    def test_no_duplicates_unchanged(self):
        deduped, removed = dedupe_normalized_events(normalized_kills())
        self.assertEqual(len(deduped), 33)
        self.assertEqual(removed, 0)


class FakeReplayAPI:
    """Playhead advances on poll; events() returns everything so far,
    including regenerated copies under new EventIDs."""

    def __init__(self, length, events, poll_step=0.4):
        self.length = length
        self.all_events = events
        self.poll_step = poll_step
        self.t = 0.0
        self.paused = True
        self.speed = 1.0

    def playback(self):
        pb = {"time": self.t, "length": self.length,
              "paused": self.paused, "speed": self.speed,
              "seeking": False}
        if not self.paused:
            self.t += self.speed * self.poll_step
        return pb

    def set_playback(self, paused=None, speed=None):
        if paused is not None:
            self.paused = paused
        if speed is not None:
            self.speed = speed

    def seek(self, t):
        self.t = t
        return t

    def events(self):
        return [dict(e) for e in self.all_events
                if e["EventTime"] <= self.t]


def raw_kill(eid, t, killer, victim):
    return {"EventID": eid, "EventName": "ChampionKill",
            "EventTime": t, "KillerName": killer,
            "VictimName": victim, "Assisters": []}


class ScanKillsDedupeTests(unittest.TestCase):
    def test_regenerated_copies_do_not_double_the_scan(self):
        length = 1200.0
        events = []
        for i in range(33):
            t = 100.0 + i * 30.0
            events.append(raw_kill(2 + i * 2, t,
                                   f"Player{i % 5}",
                                   f"Opponent{i % 5}"))
            # Regenerated copy, new EventID, same content.
            events.append(raw_kill(1000 + i, t,
                                   f"Player{i % 5}",
                                   f"Opponent{i % 5}"))
        api = FakeReplayAPI(length, events)
        result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                            event_mode="both")
        self.assertTrue(result.complete)
        self.assertEqual(len(result.events), 33)
        self.assertEqual(result.duplicates_removed, 33)

    def test_partial_resume_meets_regenerated_copies(self):
        # Partial holds the first 20 kills; on resume the API returns
        # regenerated copies of everything under new EventIDs.
        length = 1200.0
        events = []
        for i in range(33):
            t = 100.0 + i * 30.0
            events.append(raw_kill(2000 + i, t,
                                   f"Player{i % 5}",
                                   f"Opponent{i % 5}"))
        partial_events = []
        for i in range(20):
            t = 100.0 + i * 30.0
            partial_events.append(raw_kill(2 + i * 2, t,
                                           f"Player{i % 5}",
                                           f"Opponent{i % 5}"))
        with tempfile.TemporaryDirectory() as tmp:
            partial_path = Path(tmp) / "match.scan-partial.json"
            partial_path.write_text(json.dumps({
                "schema": "AC_MONTAGE_SCAN_PARTIAL_V1",
                "length": length,
                "last_time": 100.0 + 19 * 30.0,
                "events": partial_events,
            }), encoding="utf-8")
            api = FakeReplayAPI(length, events)
            result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                                event_mode="both",
                                partial_path=partial_path)
        self.assertTrue(result.complete)
        self.assertEqual(len(result.events), 33)
        self.assertGreaterEqual(result.duplicates_removed, 20)


class SavedScanDedupeTests(unittest.TestCase):
    def _write_saved(self, root, events, length=1200.0):
        rofl = Path(root) / "JP1-000000000.rofl"
        rofl.write_bytes(b"")
        saved = Path(root) / "JP1-000000000.scan-events.json"
        saved.write_text(json.dumps({
            "schema": "AC_MONTAGE_EVENT_EXPORT_V1",
            "complete": True,
            "length": length,
            "events": events,
            "identity": "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED",
        }), encoding="utf-8")
        return rofl

    def test_doubled_saved_scan_loads_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            rofl = self._write_saved(tmp, doubled(normalized_kills()))
            result = load_saved_scan(rofl, 1200.0)
        self.assertIsNotNone(result)
        self.assertEqual(len(result.events), 33)
        self.assertEqual(result.duplicates_removed, 33)
        self.assertTrue(result.reused)

    def test_clean_saved_scan_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            rofl = self._write_saved(tmp, normalized_kills())
            result = load_saved_scan(rofl, 1200.0)
        self.assertIsNotNone(result)
        self.assertEqual(len(result.events), 33)
        self.assertEqual(result.duplicates_removed, 0)

    def test_write_events_json_never_persists_duplicates(self):
        from core.scanner import ScanResult
        result = ScanResult(66, [], 1200.0, True,
                            doubled(normalized_kills()))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.scan-events.json"
            write_events_json(result, dest)
            data = json.loads(dest.read_text(encoding="utf-8"))
        self.assertEqual(len(data["events"]), 33)


if __name__ == "__main__":
    unittest.main()
