# -*- coding: utf-8 -*-
"""Tagged Riot ID names + duplicate event feed (PC test 3).

2026-12-14 PC failure: target '[RED] アフェリオス - ゆーとく#omti'
-- selectionName set to the tagged form read back empty and the
camera attach failed.  The same scan reported roughly tripled
kill/assist counts (18/16/33 vs 6/5/11 before), consistent with
the cumulative event feed re-firing events after a seek under
new EventIDs.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from roast_app import material as rm
from roast_app.replay_api import Player, fetch_players, scan_match


class TaggedPlayerListApi:
    def playerlist(self):
        return [
            {"summonerName": "ゆーとく#omti",
             "championName": "アフェリオス",
             "rawChampionName": "game_character_displayname_Aphelios",
             "team": "CHAOS"},
            {"summonerName": "Enemy#JP1", "championName": "アニー",
             "rawChampionName": "game_character_displayname_Annie",
             "team": "ORDER",
             "riotIdGameName": "Enemy", "riotIdTagLine": "JP1"},
        ]


class FetchPlayersTaggedTest(unittest.TestCase):
    def test_name_and_tag_split(self):
        players, _warning = fetch_players(TaggedPlayerListApi())
        p = players[0]
        self.assertEqual(p.name, "ゆーとく#omti")
        self.assertEqual(p.game_name, "ゆーとく")
        self.assertEqual(p.tag, "omti")
        self.assertEqual(p.riot_id, "ゆーとく#omti")
        # Camera attaches by the bare game name, never the tag.
        self.assertEqual(p.selection_name, "ゆーとく")
        self.assertIn("ゆーとく#omti", p.label())


class RejectingCameraApi:
    """Client that rejects the tagged selectionName (empty
    readback) but accepts the bare game name."""

    def __init__(self, accept=("ゆーとく",)):
        self.accept = accept
        self.state = {"cameraMode": "top", "cameraAttached": True,
                      "selectionName": ""}
        self.tried = []

    def set_render(self, **kw):
        name = kw.get("selectionName", "")
        self.tried.append(name)
        self.state = {
            "cameraMode": "top", "cameraAttached": True,
            "selectionName": name if name in self.accept else "",
            "cameraPosition": {"x": 1, "y": 2, "z": 3},
        }

    def render(self):
        return dict(self.state)


def tagged_player():
    return Player(name="ゆーとく#omti", riot_id="ゆーとく#omti",
                  champion="アフェリオス", champion_raw="Aphelios",
                  team="CHAOS", selection_name="ゆーとく#omti",
                  game_name="ゆーとく", tag="omti")


class CameraCandidateTest(unittest.TestCase):
    def test_candidates_game_name_first(self):
        cands = rm._selection_candidates(tagged_player())
        self.assertEqual(cands[0], "ゆーとく")
        self.assertIn("ゆーとく#omti", cands)
        self.assertEqual(cands[-1], "アフェリオス")

    def test_tagged_selection_name_falls_back_to_game_name(self):
        api = RejectingCameraApi()
        logs = []
        state = rm.set_auto_overhead_camera(
            api, tagged_player(), logs.append, interval=0)
        self.assertEqual(state["selectionName"], "ゆーとく")
        self.assertEqual(api.tried[0], "ゆーとく")
        self.assertTrue(any("設定OK" in line for line in logs))

    def test_rejected_candidate_then_next_adopted(self):
        # Only the champion name is accepted: earlier candidates
        # must be tried, logged, and skipped.
        api = RejectingCameraApi(accept=("Aphelios",))
        logs = []
        state = rm.set_auto_overhead_camera(
            api, tagged_player(), logs.append, interval=0)
        self.assertEqual(state["selectionName"], "Aphelios")
        self.assertTrue(any("候補が通りませんでした" in line
                            for line in logs))

    def test_all_candidates_fail_lists_tried(self):
        api = RejectingCameraApi(accept=())
        logs = []
        with self.assertRaises(rm.RoastMaterialError) as ctx:
            rm.set_auto_overhead_camera(
                api, tagged_player(), logs.append, interval=0)
        msg = str(ctx.exception)
        self.assertIn("ゆーとく→selectionName=", msg)
        self.assertIn("ゆーとく#omti→selectionName=", msg)


class DuplicateEventFeedTest(unittest.TestCase):
    def test_extract_scenes_dedupes_same_kill(self):
        player = tagged_player()
        events = []
        for i in range(3):  # same kill re-fired, new EventIDs
            events.append({
                "EventName": "ChampionKill", "EventID": 10 + i,
                "EventTime": 649.0, "KillerName": "アニー使い",
                "VictimName": "ゆーとく", "Assisters": []})
        events.append({
            "EventName": "ChampionKill", "EventID": 99,
            "EventTime": 799.0, "KillerName": "ゆーとく",
            "VictimName": "アニー使い", "Assisters": ["味方"]})
        scenes = rm.extract_scenes(events, player, [player])
        self.assertEqual([s["kind"] for s in scenes],
                         ["death", "kill"])

    def test_scan_dedupes_refired_events(self):
        class Api:
            def __init__(self):
                self.pb = {"time": 0.0, "length": 160.0,
                           "paused": True, "speed": 1.0,
                           "seeking": False}
                self.polls = 0

            def playback(self):
                if not self.pb["paused"]:
                    self.pb["time"] = min(
                        self.pb["length"], self.pb["time"] + 80.0)
                return dict(self.pb)

            def set_playback(self, **kw):
                self.pb.update(kw)

            def eventdata(self):
                # Same kill each poll, EventID grows (re-fired).
                self.polls += 1
                return [{"EventID": self.polls,
                         "EventName": "ChampionKill",
                         "EventTime": 50.0,
                         "KillerName": "Enemy",
                         "VictimName": "ゆーとく",
                         "Assisters": []}]

        result = scan_match(Api(), poll_seconds=0)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.total_events, 1)


if __name__ == "__main__":
    unittest.main()
