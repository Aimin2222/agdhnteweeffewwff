"""capture_bridge event matching aligned with match_scan (2026-12-11).

PC measurement: the pre-filming recheck passed (21 kills, max time
diff 0.139s, no assist diffs) but bind_capture_arguments then stopped
with "live event ID or time differs" because it demanded the same
event ID and a time difference within 0.00002s between two separate
scans.  Matching now pairs by order/killer/victim with a 0.5s
tolerance, like the same-match verification and match_scan.
"""
import copy
import unittest

from core.players import Player
from core.scanner import ScanResult
from montage_studio.capture_bridge import bind_capture_arguments
from montage_studio.planner import PlanError
from test_montage_studio_preview import EVENTS, SYNC, plan


class CaptureBridgeAlignedTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.events = copy.deepcopy(EVENTS)
        self.player = Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                             selection_name="Ahri")
        self.approved = {"BLUE": ["third"]}

    def bind(self, live_events, shot=None):
        scan = ScanResult(3, [], 9., True, live_events)
        return bind_capture_arguments(
            shot or self.plan["shots"][0], sync=SYNC,
            source_events=self.events, scan=scan, player=self.player,
            aliases=["Owner"], approved=self.approved,
            same_replay_confirmed=True)

    def test_measured_time_diff_and_id_space_difference_pass(self):
        # Separate scan: every time shifted by the measured 0.139s
        # and event IDs in a different space (API ids, not sequential).
        live = [dict(e, event_id=e["event_id"] * 10 + 2,
                     time=e["time"] + 0.139) for e in EVENTS]
        args = self.bind(live)
        self.assertEqual([k.event_id for k in args.kills],
                         [e["event_id"] for e in live[:len(args.kills)]])
        self.assertEqual([k.victim for k in args.kills],
                         [e["victim"] for e in EVENTS[:len(args.kills)]])

    def test_assist_difference_alone_does_not_stop(self):
        live = copy.deepcopy(EVENTS)
        live[0]["assisters"] = ["Helper"]
        args = self.bind(live)
        self.assertTrue(args.kills)

    def test_killer_mismatch_stops_with_japanese_detail(self):
        live = copy.deepcopy(EVENTS)
        live[0]["killer"] = "SomeoneElse"
        with self.assertRaises(PlanError) as ctx:
            self.bind(live)
        message = str(ctx.exception)
        self.assertIn("キラー／被害者が違います", message)
        self.assertIn("SomeoneElse", message)

    def test_time_diff_over_tolerance_stops_with_detail(self):
        live = [dict(e, time=e["time"] + 0.51) for e in EVENTS]
        with self.assertRaises(PlanError) as ctx:
            self.bind(live)
        self.assertIn("キル時刻の差が大きすぎます", str(ctx.exception))

    def test_missing_live_event_stops_with_detail(self):
        live = copy.deepcopy(EVENTS[1:])
        with self.assertRaises(PlanError) as ctx:
            self.bind(live)
        self.assertIn("見つかりません", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
