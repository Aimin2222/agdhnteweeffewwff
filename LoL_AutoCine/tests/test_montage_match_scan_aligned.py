"""match_scan aligned with same-match verification (2026-12-11).

Separate scans of the same replay stopped filming with a bare
"同一試合イベント確認HOLD" because match_scan demanded identical
event-id sets, times within 0.00002s and exact assist lists.  The
criteria now match the combined same-match verification: pair by
time order, count/killer/victim equal, time diff within 0.5s,
assist-only differences counted but not stopping.  HOLD messages
must say what differs.  Synthetic data only.
"""
import copy
import unittest
from types import SimpleNamespace

from montage_studio.live_capture import match_scan
from montage_studio.planner import PlanError
from core.replay_api import connection_lost_message


def ev(eid, t, killer="Alpha", victim="Bravo", assists=()):
    return {"event_id": eid, "time": t, "killer": killer,
            "victim": victim, "assisters": list(assists)}


BASE = [ev(2, 100.0, "Alpha", "Bravo", ["Charlie"]),
        ev(4, 200.0, "Delta", "Echo"),
        ev(5, 300.0, "Alpha", "Foxtrot", ["Delta", "Echo"])]
EXPORT = {"complete": True, "length": 960.0}


def scan(events, length=960.0, complete=True):
    return SimpleNamespace(events=events, length=length,
                           complete=complete)


class MatchScanAlignmentTests(unittest.TestCase):
    def test_small_time_diffs_and_id_space_pass(self):
        fresh = [ev(10, 100.18, "Alpha", "Bravo", ["Charlie"]),
                 ev(11, 199.9, "Delta", "Echo"),
                 ev(12, 300.4, "Alpha", "Foxtrot", ["Delta", "Echo"])]
        summary = match_scan(EXPORT, BASE, scan(fresh))
        self.assertEqual(summary["events"], 3)
        self.assertAlmostEqual(summary["max_time_diff"], 0.4, places=6)
        self.assertEqual(summary["assist_diffs"], 0)

    def test_assist_only_difference_does_not_stop(self):
        fresh = copy.deepcopy(BASE)
        fresh[0]["assisters"] = []
        fresh[2]["assisters"] = ["Delta"]
        summary = match_scan(EXPORT, BASE, scan(fresh))
        self.assertEqual(summary["assist_diffs"], 2)

    def test_count_mismatch_stops_with_detail(self):
        with self.assertRaises(PlanError) as cm:
            match_scan(EXPORT, BASE, scan(BASE[:-1]))
        msg = str(cm.exception)
        self.assertIn("同一試合イベント確認HOLD", msg)
        self.assertIn("元3件／新2件", msg)

    def test_killer_mismatch_stops_with_detail(self):
        fresh = copy.deepcopy(BASE)
        fresh[1]["killer"] = "Golf"
        with self.assertRaises(PlanError) as cm:
            match_scan(EXPORT, BASE, scan(fresh))
        msg = str(cm.exception)
        self.assertIn("キラー／被害者", msg)
        self.assertIn("2件目", msg)

    def test_large_time_diff_stops_with_detail(self):
        fresh = copy.deepcopy(BASE)
        fresh[2]["time"] = 300.51
        with self.assertRaises(PlanError) as cm:
            match_scan(EXPORT, BASE, scan(fresh))
        msg = str(cm.exception)
        self.assertIn("時刻の差", msg)
        self.assertIn("0.51秒", msg)

    def test_length_and_complete_still_required(self):
        with self.assertRaises(PlanError) as cm:
            match_scan(EXPORT, BASE, scan(BASE, length=900.0))
        self.assertIn("リプレイ長不一致", str(cm.exception))
        with self.assertRaises(PlanError):
            match_scan(EXPORT, BASE, scan(BASE, complete=False))
        with self.assertRaises(PlanError):
            match_scan({"complete": False, "length": 960.0},
                       BASE, scan(BASE))

    def test_connection_message_mentions_recording_apps(self):
        msg = connection_lost_message(RuntimeError("boom"))
        self.assertIn("dor.gg", msg)
        self.assertIn("録画アプリを終了", msg)


if __name__ == "__main__":
    unittest.main()
