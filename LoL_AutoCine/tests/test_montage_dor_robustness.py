"""Tests for dor.gg JSON robustness (combined-fix18).

Synthetic fixtures only; no real player names or PUUIDs.

* GameEnd missing -> match length from gameDuration / clipEndTime,
  warning recorded, load succeeds
* GameEnd missing and no usable length -> PlanError with next action
* recording filename != Full filename, plausible offset -> loads with
  strong warning, production blocked until filename_confirmed
* recording filename != Full filename, implausible offset -> stops
  with concrete guidance (JSON may be overwritten by a later match)
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.dor_flow import DorFlow
from montage_studio.planner import PlanError

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}
FULL_NAME = "2026-01-01 10-00-00.mp4"


def total_events(with_game_end=True):
    events = [
        {"EventID": 0, "EventName": "GameStart", "EventTime": 0.02},
        {"EventID": 1, "EventName": "ChampionKill", "EventTime": 100.0,
         "KillerName": "Aki", "VictimName": "Fay", "Assisters": []},
        {"EventID": 2, "EventName": "ChampionKill", "EventTime": 300.0,
         "KillerName": "Aki", "VictimName": "Gil", "Assisters": []},
        {"EventID": 3, "EventName": "TurretKilled", "EventTime": 590.0},
    ]
    if with_game_end:
        events.append({"EventID": 4, "EventName": "GameEnd",
                       "EventTime": 600.0, "Result": "Win"})
    return {"playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
            "totalEvents": events}


def clip_events(game_duration=None, full_name=FULL_NAME,
                clip_end=602.5):
    basic = {"summonerName": "Aki#001", "champion": "Ahri",
             "matchId": 12345, "appVersion": "1.9.4"}
    if game_duration is not None:
        basic["gameDuration"] = game_duration
    return {full_name: {"clipData": {"eventType": "Full",
                                     "clipEndTime": clip_end},
                        "eventData": []},
            "basicGameData": basic}


DURATION = 611.0  # clipEnd 602.5 + offset 8.5


class DorRobustnessTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.total_path = self.root / "TotalEvents.json"
        self.clip_path = self.root / "ClipEvents.json"

    def _load(self, total=None, clip=None, duration=DURATION,
              recording_name=FULL_NAME):
        recording = self.root / recording_name
        recording.write_bytes(b"")
        self.total_path.write_text(json.dumps(
            total if total is not None else total_events()),
            encoding="utf-8")
        self.clip_path.write_text(json.dumps(
            clip if clip is not None else clip_events()),
            encoding="utf-8")
        return DorFlow().load(recording, self.total_path,
                              self.clip_path, duration)


class MissingGameEndTests(DorRobustnessTestCase):
    def test_game_duration_fallback(self):
        flow = self._load(total=total_events(with_game_end=False),
                          clip=clip_events(game_duration=598.0))
        self.assertEqual(flow.game_length, 598.0)
        self.assertEqual(flow.export["length"], 598.0)
        self.assertTrue(any("GameEnd" in w and "gameDuration" in w
                            for w in flow.warnings), flow.warnings)
        flow.ensure_producible()  # producible without confirmation

    def test_clip_end_fallback_without_game_duration(self):
        flow = self._load(total=total_events(with_game_end=False),
                          clip=clip_events())
        self.assertEqual(flow.game_length, 602.5)
        self.assertTrue(any("clipEndTime" in w for w in flow.warnings),
                        flow.warnings)

    def test_short_game_duration_falls_back_to_clip_end(self):
        # gameDuration shorter than the last kill cannot be the length.
        flow = self._load(total=total_events(with_game_end=False),
                          clip=clip_events(game_duration=200.0))
        self.assertEqual(flow.game_length, 602.5)

    def test_no_usable_length_stops_with_guidance(self):
        # clipEnd before the last kill and no gameDuration.
        with self.assertRaises(PlanError) as ctx:
            self._load(total=total_events(with_game_end=False),
                       clip=clip_events(clip_end=250.0),
                       duration=258.5)
        self.assertIn("別の試合", str(ctx.exception))

    def test_game_end_present_unchanged(self):
        flow = self._load()
        self.assertEqual(flow.game_length, 600.0)
        self.assertFalse(any("GameEnd" in w for w in flow.warnings))


class FilenameMismatchTests(DorRobustnessTestCase):
    def test_plausible_offset_loads_with_warning_and_gate(self):
        flow = self._load(recording_name="renamed-recording.mp4")
        self.assertEqual(flow.filename_mismatch,
                         ("renamed-recording.mp4", FULL_NAME))
        self.assertTrue(flow.needs_filename_confirmation)
        self.assertTrue(any("上書き" in w and FULL_NAME in w
                            for w in flow.warnings), flow.warnings)
        with self.assertRaises(PlanError) as ctx:
            flow.ensure_producible()
        self.assertIn("上書き", str(ctx.exception))
        flow.ensure_producible(filename_confirmed=True)

    def test_implausible_offset_stops_with_guidance(self):
        # Duration far from clipEnd: offset +397.5s, not the same match.
        with self.assertRaises(PlanError) as ctx:
            self._load(recording_name="2026-01-01 09-00-00.mp4",
                       duration=1000.0)
        message = str(ctx.exception)
        self.assertIn("別の試合", message)
        self.assertIn("上書き", message)
        self.assertIn(FULL_NAME, message)
        self.assertIn("対処", message)

    def test_matching_name_no_gate(self):
        flow = self._load()
        self.assertIsNone(flow.filename_mismatch)
        self.assertFalse(flow.needs_filename_confirmation)
        flow.ensure_producible()


if __name__ == "__main__":
    unittest.main()
