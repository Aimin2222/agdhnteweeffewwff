"""fix65: dor.gg pair validation must not reject same-match JSON.

PC report: 「ClipEvents.json と TotalEvents.json が同じ試合のものか
確認してください」repeatedly blocked loading.  The old cross-checks
were +-0.01s on EventTime and clip window, exact champion names and
exact summonerName#tag.  Now TotalEvents is the source of truth:
format differences / missing fields / minor mismatches load with
warnings; only a pair that really looks like different matches stops,
with the concrete condition in the message.

Run from the staging root:
    python3 tests/test_montage_fix65_dor_pair.py
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio.dor_flow import DorFlow
from montage_studio.planner import PlanError
from test_montage_dor_flow import DURATION, clip_events, total_events

HIGHLIGHT = "DOR 2026-01-01 10-03-30.mp4"
FULL = "2026-01-01 10-00-00.mp4"


class Fix65DorPairTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.recording = self.root / FULL
        self.recording.write_bytes(b"")
        self.total_path = self.root / "TotalEvents.json"
        self.clip_path = self.root / "ClipEvents.json"

    def _load(self, clip=None, total=None):
        self.total_path.write_text(json.dumps(
            total if total is not None else total_events()),
            encoding="utf-8")
        self.clip_path.write_text(json.dumps(
            clip if clip is not None else clip_events()),
            encoding="utf-8")
        return DorFlow().load(self.recording, self.total_path,
                              self.clip_path, DURATION)

    def test_rounded_event_time_and_window_edge_load(self):
        clip = clip_events()
        row = clip[HIGHLIGHT]["eventData"][0]
        row["EventTime"] = 200.4          # rounded / approx
        clip[HIGHLIGHT]["clipData"]["recOffsetSec"] = 201.0
        flow = self._load(clip=clip)      # event 1s before window
        self.assertEqual(flow.selected.name, "Aki")

    def test_unknown_highlight_event_id_warns_not_stops(self):
        clip = clip_events()
        clip[HIGHLIGHT]["eventData"].append(
            {"EventID": 99, "EventName": "ChampionKill",
             "EventTime": 201.0, "KillerName": "Ahri",
             "VictimName": "Fiora", "Assisters": []})
        flow = self._load(clip=clip)
        self.assertTrue(any("全体イベントにありません" in w
                            for w in flow.warnings), flow.warnings)

    def test_champion_name_spelling_warns_not_stops(self):
        clip = clip_events()
        clip[HIGHLIGHT]["eventData"][0]["KillerName"] = "アーリ"
        flow = self._load(clip=clip)
        self.assertTrue(any("チャンピオン名" in w
                            for w in flow.warnings), flow.warnings)

    def test_event_id_string_and_float_forms_load(self):
        clip = clip_events()
        clip[HIGHLIGHT]["eventData"][0]["EventID"] = "3"
        flow = self._load(clip=clip)
        self.assertEqual(flow.selected.name, "Aki")
        clip[HIGHLIGHT]["eventData"][0]["EventID"] = 3.0
        flow = self._load(clip=clip)
        self.assertEqual(flow.selected.name, "Aki")

    def test_missing_rec_offset_derived_with_warning(self):
        clip = clip_events()
        del clip[HIGHLIGHT]["clipData"]["recOffsetSec"]
        flow = self._load(clip=clip)
        self.assertTrue(any("recOffsetSec" in w
                            for w in flow.warnings), flow.warnings)

    def test_extra_entry_and_broken_basic_load(self):
        clip = clip_events()
        clip["metadata"] = {"version": 2}
        clip["broken.mp4"] = {"clipData": {"eventType": "Kill"}}
        flow = self._load(clip=clip)
        self.assertTrue(any("読み飛ばしました" in w
                            for w in flow.warnings), flow.warnings)
        clip = clip_events()
        clip["basicGameData"] = "broken"
        flow = self._load(clip=clip)
        self.assertIsNone(flow.selected)

    def test_multiple_full_picks_longest_with_warning(self):
        clip = clip_events()
        clip["copy.mp4"] = {"clipData": {"eventType": "Full",
                                         "clipEndTime": 500.0},
                            "eventData": []}
        flow = self._load(clip=clip)
        self.assertEqual(flow.full_clip_end, 602.5)
        self.assertTrue(any("Full）が2件" in w
                            for w in flow.warnings), flow.warnings)

    def test_highlight_after_full_end_warns(self):
        clip = clip_events()
        clip[HIGHLIGHT]["clipData"]["clipEndTime"] = 700.0
        flow = self._load(clip=clip)
        self.assertTrue(any("全体録画の終了時刻" in w
                            for w in flow.warnings), flow.warnings)

    def test_summoner_name_only_and_champion_diff_load(self):
        clip = clip_events()
        clip["basicGameData"]["summonerName"] = "aki"
        clip["basicGameData"]["champion"] = "アーリ"
        flow = self._load(clip=clip)
        self.assertEqual(flow.selected.name, "Aki")
        self.assertTrue(flow.auto_selected)

    def test_summoner_not_in_roster_manual_pick(self):
        clip = clip_events()
        clip["basicGameData"]["summonerName"] = "Zed#000"
        flow = self._load(clip=clip)
        self.assertIsNone(flow.selected)
        self.assertTrue(any("手で選んでください" in w
                            for w in flow.warnings), flow.warnings)

    def test_really_different_match_stops_with_reason(self):
        clip = clip_events()
        clip[HIGHLIGHT]["eventData"] = [
            {"EventID": 90 + i, "EventName": "ChampionKill",
             "EventTime": 190.0 + i, "KillerName": "Ahri",
             "VictimName": "Fiora", "Assisters": []}
            for i in range(3)]
        with self.assertRaises(PlanError) as ctx:
            self._load(clip=clip)
        self.assertIn("1件も一致しませんでした", str(ctx.exception))
        self.assertIn("別試合", str(ctx.exception))

    def test_different_match_single_event_and_stranger_stops(self):
        clip = clip_events()
        clip[HIGHLIGHT]["eventData"][0]["EventID"] = 99
        clip["basicGameData"]["summonerName"] = "Zed#000"
        with self.assertRaises(PlanError) as ctx:
            self._load(clip=clip)
        self.assertIn("別試合", str(ctx.exception))

    def test_no_full_stops_with_concrete_reason(self):
        clip = clip_events()
        del clip[FULL]
        with self.assertRaises(PlanError) as ctx:
            self._load(clip=clip)
        self.assertIn("Full）が ClipEvents.json にありません",
                      str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
