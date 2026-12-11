"""Subset same-match acceptance (dor 30 vs scan 33, 2026-12-11).

Synthetic data only; no real player names.
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.combined_flow import compare_events
from montage_studio.live_capture import match_scan
from montage_studio.planner import PlanError

NAMES = ["Alpha", "Bravo", "Charlie", "Delta", "Echo",
         "Foxtrot", "Golf", "Hotel", "India", "Juliett"]


def kills(count, *, start_id=0, skip=(), shift=0.0):
    rows = []
    for i in range(count):
        if i in skip:
            continue
        rows.append({
            "event_id": start_id + i,
            "time": 100.0 + 30.0 * i + shift,
            "killer": NAMES[i % 10],
            "victim": NAMES[(i + 5) % 10],
            "assisters": [NAMES[(i + 1) % 10]],
        })
    return rows


class SubsetCompareTests(unittest.TestCase):
    def test_dor_30_subset_of_scan_33_accepted(self):
        dor = kills(33, skip=(5, 17, 29))
        scan = kills(33, start_id=100, shift=0.06)
        self.assertEqual(len(dor), 30)
        report = compare_events(dor, scan)
        self.assertTrue(report.subset)
        self.assertEqual(report.canonical, "scan")
        self.assertFalse(report.mismatches)
        self.assertTrue(report.warnings)
        self.assertIn("30件", report.warnings[0])
        self.assertIn("33件", report.warnings[0])
        self.assertLessEqual(report.max_time_diff, 0.5)

    def test_scan_subset_of_dor_accepted_dor_canonical(self):
        dor = kills(33)
        scan = kills(33, start_id=100, skip=(2, 20), shift=-0.04)
        report = compare_events(dor, scan)
        self.assertTrue(report.subset)
        self.assertEqual(report.canonical, "dor")
        self.assertTrue(report.warnings)

    def test_different_match_rejected(self):
        dor = kills(30)
        scan = kills(33, start_id=100, shift=45.0)
        report = compare_events(dor, scan)
        self.assertIsNone(report.canonical)
        self.assertTrue(report.mismatches)

    def test_unmatched_killer_rejected(self):
        dor = kills(33, skip=(5, 17, 29))
        dor[10] = dict(dor[10], killer="Zulu")
        scan = kills(33, start_id=100, shift=0.06)
        report = compare_events(dor, scan)
        self.assertIsNone(report.canonical)

    def test_too_few_matches_rejected(self):
        dor = kills(33)[:5]
        scan = kills(33, start_id=100, shift=0.05)
        report = compare_events(dor, scan)
        self.assertIsNone(report.canonical)
        self.assertTrue(any("少なすぎ" in m for m in report.mismatches))

    def test_equal_counts_unchanged(self):
        report = compare_events(kills(10), kills(10, start_id=50,
                                                 shift=0.05))
        self.assertFalse(report.subset)
        self.assertEqual(report.canonical, "scan")
        self.assertFalse(report.warnings)


class MatchScanSubsetTests(unittest.TestCase):
    def _scan(self, events, length=1200.0):
        return SimpleNamespace(complete=True, events=events,
                               length=length)

    def test_subset_accepted(self):
        expected = kills(33)
        fresh = kills(33, start_id=100, skip=(5, 17, 29), shift=0.05)
        result = match_scan({"complete": True, "length": 1200.0},
                            expected, self._scan(fresh))
        self.assertTrue(result["subset"])
        self.assertEqual(result["missing"], 3)
        self.assertEqual(result["events"], 33)

    def test_different_match_rejected(self):
        expected = kills(30)
        fresh = kills(33, start_id=100, shift=45.0)
        with self.assertRaises(PlanError):
            match_scan({"complete": True, "length": 1200.0},
                       expected, self._scan(fresh))


if __name__ == "__main__":
    unittest.main()
