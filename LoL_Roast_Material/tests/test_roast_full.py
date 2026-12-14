# -*- coding: utf-8 -*-
"""Full-match material: chunks, speed normalization, HUD, JSON.

Run: python3 -m unittest tests.test_roast_full
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))

from roast_app import material as M
from roast_app.replay_api import Player


def roster():
    return [
        Player(name="Aimin", champion="カリスタ",
               champion_raw="Kalista", team="ORDER",
               selection_name="Aimin", game_name="Aimin"),
        Player(name="foe", champion="カイ＝サ",
               champion_raw="Kaisa", team="CHAOS",
               selection_name="foe", game_name="foe"),
    ]


def scan(length=400.0):
    events = [
        {"EventName": "ChampionKill", "EventID": 1,
         "EventTime": 100.0, "KillerName": "Aimin",
         "VictimName": "foe", "Assisters": []},
        {"EventName": "DragonKill", "EventID": 2,
         "EventTime": 200.0, "KillerName": "Aimin"},
    ]
    return SimpleNamespace(events=events, length=length,
                           complete=True, total_events=len(events))


class FakeApi:
    def __init__(self):
        self.render_calls = []

    def set_playback(self, **kw):
        pass

    def set_render(self, **kw):
        self.render_calls.append(kw)

    def render(self):
        return dict(M.HUD_FIELDS)


class ChunkPlanTest(unittest.TestCase):
    def test_chunks_cover_whole_match(self):
        segs = M.plan_full_chunks(400.0, 180.0)
        self.assertEqual([(s["start"], s["end"]) for s in segs],
                         [(0.0, 180.0), (180.0, 360.0),
                          (360.0, 400.0)])
        self.assertEqual([s["video_start"] for s in segs],
                         [0.0, 180.0, 360.0])

    def test_bad_length_rejected(self):
        with self.assertRaises(M.RoastMaterialError):
            M.plan_full_chunks(0)


class NormalizeTest(unittest.TestCase):
    def test_speed_footage_stretched_back(self):
        # 180s match chunk filmed at 8x -> 22.5s container.
        vf = M.normalize_vf(22.5, 180.0)
        self.assertIn("setpts=PTS*8.000000", vf)

    def test_stretched_timestamps_compressed(self):
        vf = M.normalize_vf(360.0, 180.0)
        self.assertIn("setpts=PTS*0.500000", vf)

    def test_already_normal_unchanged(self):
        self.assertNotIn("setpts", M.normalize_vf(180.5, 180.0))

    def test_effective_fps(self):
        self.assertEqual(M.effective_fps(8.0), 7.5)
        self.assertEqual(M.effective_fps(1.0), 60.0)


class HudTest(unittest.TestCase):
    def test_hud_fields(self):
        self.assertTrue(M.HUD_FIELDS["interfaceAll"])
        self.assertTrue(M.HUD_FIELDS["interfaceMinimap"])
        self.assertTrue(M.HUD_FIELDS["healthBarChampions"])
        self.assertFalse(M.HUD_FIELDS["interfaceChat"])
        self.assertFalse(M.HUD_FIELDS["interfaceTimeline"])

    def test_apply_hud_best_effort(self):
        api = FakeApi()
        shown = M.apply_hud(api)
        self.assertEqual(api.render_calls[0], M.HUD_FIELDS)
        self.assertTrue(shown["interfaceMinimap"])

        class Broken:
            def set_render(self, **kw):
                raise RuntimeError("nope")
        self.assertEqual(M.apply_hud(Broken()), {})


class ProduceFullTest(unittest.TestCase):
    def test_full_material_end_to_end_with_recorder(self):
        players = roster()
        filmed = []

        def recorder(api, player, segment, clip, progress, stop):
            filmed.append((segment["start"], segment["end"]))
            Path(clip).write_bytes(b"fake")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(M, "find_ffmpeg_tools",
                                  return_value=("ffmpeg", "ffprobe")), \
                mock.patch.object(M, "detect_encoder_report",
                                  return_value=("libx264", "test", None)), \
                mock.patch.object(
                    M, "assemble",
                    side_effect=lambda clips, segs, out, *a, **k:
                    Path(out).write_bytes(b"joined")), \
                mock.patch.object(M, "verify_clip_not_black",
                                  return_value=100.0):
            result = M.produce_full_material(
                FakeApi(), players[0], players, scan(), tmp,
                recorder=recorder, capture_speed=8.0,
                chunk_seconds=180.0, now=1700000000)
            self.assertEqual(filmed, [(0.0, 180.0), (180.0, 360.0),
                                      (360.0, 400.0)])
            self.assertEqual(result["mode"], "full")
            self.assertEqual(result["kills"], 1)
            doc = json.loads(Path(result["events"]).read_text(
                encoding="utf-8"))
            self.assertEqual(doc["mode"], "full")
            self.assertEqual(doc["capture"]["speed"], 8.0)
            self.assertEqual(doc["capture"]["effective_fps"], 7.5)
            self.assertTrue(
                doc["capture"]["video_time_equals_match_time"])
            self.assertEqual(doc["scenes"][0]["video_time"], 100.0)
            self.assertEqual(len(doc["scan_events"]), 2)
            self.assertEqual(len(doc["chunks"]), 3)
            self.assertIn("_roast_full_material.mp4",
                          result["material"])

    def test_bad_speed_rejected(self):
        players = roster()
        with self.assertRaises(M.RoastMaterialError):
            M.produce_full_material(
                FakeApi(), players[0], players, scan(), "/tmp",
                capture_speed=3.0)

    def test_scan_required(self):
        players = roster()
        with self.assertRaises(M.RoastMaterialError):
            M.produce_full_material(
                FakeApi(), players[0], players, None, "/tmp")


class DesktopFullWiringTest(unittest.TestCase):
    def test_full_button_and_speed_selector(self):
        src = (_APP / "roast_app" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertIn("フル解説素材を作成（全自動）", src)
        self.assertIn("produce_full_material(", src)
        self.assertIn("capture_speed=speed", src)
        self.assertIn("8倍速（実効7.5fps）", src)
        from roast_app.desktop import RoastMaterialApp
        self.assertTrue(callable(
            getattr(RoastMaterialApp, "start_full_create")))


if __name__ == "__main__":
    unittest.main()


class TimelineTest(unittest.TestCase):
    def test_sample_extraction(self):
        from roast_app.replay_api import timeline_sample_from
        sample = timeline_sample_from(
            [{"summonerName": "Aimin", "championName": "カリスタ",
              "team": "ORDER", "level": 9, "isDead": False,
              "items": [{"displayName": "ブレード・オブ・ザ・ルインドキング",
                         "count": 1},
                        {"displayName": "体力ポーション", "count": 2}],
              "scores": {"kills": 2, "deaths": 1, "assists": 3,
                         "creepScore": 120, "wardScore": 4.5}}],
            {"summonerName": "Aimin", "currentGold": 850.0},
            {"gameTime": 612.34})
        self.assertEqual(sample["time"], 612.3)
        self.assertEqual(sample["active_current_gold"], 850.0)
        row = sample["players"][0]
        self.assertEqual(row["items"][1], "体力ポーション×2")
        self.assertEqual(row["creep_score"], 120)

    def test_full_json_carries_timeline_and_unavailable(self):
        players = roster()
        doc = M.full_events_document(
            [], M.plan_full_chunks(400.0), players[0], 400.0,
            "x.mp4", capture_speed=8.0,
            timeline=[{"time": 0.0, "players": []}])
        self.assertEqual(len(doc["timeline"]), 1)
        self.assertTrue(any("ゴールド" in u for u in
                            doc["timeline_note"]["unavailable"]))
        self.assertFalse(M.HUD_FIELDS["interfaceScoreboard"])
