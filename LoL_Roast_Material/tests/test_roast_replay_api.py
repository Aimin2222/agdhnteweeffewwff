# -*- coding: utf-8 -*-
"""Own replay API: players, open-replay detection, scan."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app.replay_api import (ReplayApiError, detect_open_replay,
                                  fetch_players, scan_match)


class FakeApi:
    def __init__(self):
        self.pb = {"time": 0.0, "length": 160.0, "paused": True,
                   "speed": 1.0, "seeking": False}
        self.calls = []

    def playback(self):
        return dict(self.pb)

    def set_playback(self, **kw):
        self.calls.append(kw)
        self.pb.update(kw)

    def playerlist(self):
        return [
            {"summonerName": "ゆーとく", "championName": "アフェリオス",
             "rawChampionName": "game_character_displayname_Aphelios",
             "team": "CHAOS"},
            {"summonerName": "Enemy", "championName": "アニー",
             "rawChampionName": "game_character_displayname_Annie",
             "team": "ORDER"},
        ]

    def eventdata(self):
        # Events appear as the clock passes them.
        events = [{"EventID": 1, "EventName": "ChampionKill",
                   "EventTime": 50.0, "KillerName": "Enemy",
                   "VictimName": "ゆーとく", "Assisters": []},
                  {"EventID": 2, "EventName": "ChampionKill",
                   "EventTime": 120.0, "KillerName": "ゆーとく",
                   "VictimName": "Enemy", "Assisters": []}]
        return [e for e in events if e["EventTime"] <= self.pb["time"]]


class ReplayApiTest(unittest.TestCase):
    def test_fetch_players_own_shape(self):
        players, warning = fetch_players(FakeApi())
        self.assertEqual(len(players), 2)
        self.assertEqual(players[0].champion, "アフェリオス")
        self.assertEqual(players[0].champion_raw, "Aphelios")
        self.assertEqual(players[0].selection_name, "ゆーとく")
        self.assertIn("[RED]", players[0].label())
        self.assertIn("2人", warning)

    def test_detect_open_replay(self):
        self.assertTrue(detect_open_replay(FakeApi())["running"])

        class Dead:
            def playback(self):
                raise ReplayApiError("nope")
        self.assertFalse(detect_open_replay(Dead())["running"])

    def test_scan_plays_and_collects_events(self):
        api = FakeApi()
        # Simulate the clock advancing while playing at 8x: each
        # playback() poll while unpaused jumps 40s.
        orig = api.playback

        def advancing():
            if not api.pb["paused"]:
                api.pb["time"] = min(api.pb["length"],
                                     api.pb["time"] + 40.0)
            return orig()
        api.playback = advancing
        progress = []
        result = scan_match(api, progress=progress.append,
                            poll_seconds=0)
        self.assertTrue(result.complete)
        self.assertEqual(result.length, 160.0)
        self.assertEqual([e["EventID"] for e in result.events], [1, 2])
        self.assertEqual(progress[-1], 100.0)
        # Left paused at 1x.
        self.assertTrue(api.pb["paused"])
        self.assertEqual(api.pb["speed"], 1.0)


if __name__ == "__main__":
    unittest.main()
