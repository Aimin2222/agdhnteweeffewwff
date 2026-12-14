# -*- coding: utf-8 -*-
"""Roast material app: highlight material export.

The app films kill/death/assist scenes + event JSON only; the
roast script/voice are made in the Muse from the footage.
Run: python3 -m unittest tests.test_roast_material
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))

from roast_app.replay_api import Player, ScanResult
from roast_app.material import (
    RoastMaterialError, events_document, extract_scenes,
    plan_segments, produce_material, scene_label)


def players():
    return [
        Player(name="Aimin", riot_id="Aimin#JP1", champion="カリスタ",
               champion_raw="Kalista", team="CHAOS",
               selection_name="Aimin"),
        Player(name="Ally", riot_id="Ally#JP1", champion="リサンドラ",
               champion_raw="Lissandra", team="CHAOS",
               selection_name="Ally"),
        Player(name="Enemy1", riot_id="Enemy1#JP1", champion="カイ＝サ",
               champion_raw="Kaisa", team="ORDER",
               selection_name="Enemy1"),
        Player(name="Enemy2", riot_id="Enemy2#JP1", champion="スレッシュ",
               champion_raw="Thresh", team="ORDER",
               selection_name="Enemy2"),
    ]


EVENTS = [
    {"event_id": 1, "time": 112.0, "killer": "Enemy2",
     "victim": "Aimin", "assisters": ["Enemy1"]},
    {"event_id": 2, "time": 166.0, "killer": "Aimin",
     "victim": "Enemy1", "assisters": ["Ally"]},
    {"event_id": 3, "time": 240.0, "killer": "Ally",
     "victim": "Enemy2", "assisters": ["Aimin"]},
    {"event_id": 4, "time": 300.0, "killer": "Enemy1",
     "victim": "Ally", "assisters": []},
    {"event_id": 5, "time": 730.0, "killer": "Aimin",
     "victim": "Enemy1", "assisters": ["Ally"]},
    {"event_id": 6, "time": 731.0, "killer": "Enemy2",
     "victim": "Aimin", "assisters": []},
]


class ExtractScenesTest(unittest.TestCase):
    def test_kill_death_assist_all_extracted(self):
        roster = players()
        scenes = extract_scenes(EVENTS, roster[0], roster)
        self.assertEqual([s["kind"] for s in scenes],
                         ["death", "kill", "assist", "kill", "death"])
        self.assertEqual(scenes[0]["opponent_champion"], "スレッシュ")
        self.assertEqual(scenes[1]["opponent_champion"], "カイ＝サ")
        self.assertEqual(scene_label(scenes[0]),
                         "1:52 DEATH スレッシュ")

    def test_mirror_champion_alias_does_not_match(self):
        roster = players() + [
            Player(name="Mirror", riot_id="Mirror#JP1",
                   champion="カリスタ", champion_raw="Kalista",
                   team="ORDER", selection_name="Mirror")]
        events = [{"event_id": 9, "time": 500.0, "killer": "Mirror",
                   "victim": "Ally", "assisters": []}]
        self.assertEqual(extract_scenes(events, roster[0], roster), [])

    def test_raw_eventdata_shape(self):
        roster = players()
        events = [{"EventName": "ChampionKill", "EventID": 1,
                   "EventTime": 100.0, "KillerName": "Aimin",
                   "VictimName": "Enemy1", "Assisters": []},
                  {"EventName": "DragonKill", "EventTime": 200.0}]
        scenes = extract_scenes(events, roster[0], roster)
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]["kind"], "kill")


class PlanSegmentsTest(unittest.TestCase):
    def test_overlapping_windows_merge_and_video_times(self):
        roster = players()
        scenes = extract_scenes(EVENTS, roster[0], roster)
        segments = plan_segments(scenes, match_length=1133.0)
        # kill 730 + death 731 share one segment
        self.assertEqual(len(segments), 4)
        last = segments[-1]
        self.assertEqual(len(last["scenes"]), 2)
        self.assertAlmostEqual(last["start"], 720.0)
        self.assertAlmostEqual(last["end"], 737.0)
        self.assertAlmostEqual(last["scenes"][0]["video_time"],
                               last["video_start"] + 10.0)
        self.assertAlmostEqual(last["scenes"][1]["video_time"],
                               last["video_start"] + 11.0)

    def test_window_clamped_to_match(self):
        roster = players()
        scenes = extract_scenes(EVENTS[:1], roster[0], roster)
        segments = plan_segments(scenes, match_length=115.0)
        self.assertEqual(segments[0]["end"], 115.0)

    def test_document_labels_in_json_only(self):
        # No burned-in text (Aimin 2026-12-14): scene labels live
        # in the events JSON, not in the material video.
        roster = players()
        scenes = extract_scenes(EVENTS, roster[0], roster)
        segments = plan_segments(scenes, match_length=1133.0)
        doc = events_document(scenes, segments, roster[0], 1133.0,
                              "x_roast_material.mp4")
        labels = [sc["label"] for sc in doc["scenes"]]
        self.assertIn("1:52 DEATH スレッシュ", labels)
        self.assertTrue(any("ASSIST スレッシュ" in x for x in labels))
        self.assertEqual(doc["totals"],
                         {"kills": 2, "deaths": 2, "assists": 1})
        self.assertEqual(doc["target"]["champion"], "カリスタ")
        self.assertIn("Claude", doc["note"])


class FakeApi:
    def __init__(self):
        self.calls = []

    def set_playback(self, **kw):
        self.calls.append(("set_playback", kw))

    def set_render(self, **kw):
        self.calls.append(("set_render", kw))

    def render(self):
        return {"cameraMode": "top", "cameraAttached": True,
                "selectionName": "Aimin",
                "cameraPosition": {"x": 1, "y": 2, "z": 3}}


class ProduceMaterialTest(unittest.TestCase):
    def test_produce_with_fake_recorder_and_ffmpeg(self):
        roster = players()
        scan = ScanResult(events=list(EVENTS), length=1133.0,
                          complete=True, total_events=len(EVENTS))
        recorded = []

        def fake_record(api, player, segment, clip, progress, stop):
            recorded.append((segment["start"], segment["end"]))
            Path(clip).write_bytes(b"mp4")

        import roast_app.material as rm
        saved = rm.assemble
        try:
            rm.assemble = lambda clips, segments, output, ffmpeg, work, **kw: (
                Path(output).write_bytes(b"material"))
            with tempfile.TemporaryDirectory() as tmp:
                result = produce_material(
                    FakeApi(), roster[0], roster, scan, tmp,
                    recorder=fake_record, ffmpeg="ffmpeg",
                    ffprobe="ffprobe", now=1700000000)
                self.assertTrue(Path(result["material"]).is_file())
                doc = json.loads(
                    Path(result["events"]).read_text(encoding="utf-8"))
                self.assertEqual(doc["totals"]["deaths"], 2)
                self.assertFalse(doc["test_mode"])
                self.assertFalse(result["test_mode"])
                self.assertEqual(result["segments"], 4)
                self.assertEqual(len(recorded), 4)
        finally:
            rm.assemble = saved

    def test_test_mode_films_only_first_segment(self):
        roster = players()
        scan = ScanResult(events=list(EVENTS), length=1133.0,
                          complete=True, total_events=len(EVENTS))
        recorded = []

        def fake_record(api, player, segment, clip, progress, stop):
            recorded.append((segment["start"], segment["end"]))
            Path(clip).write_bytes(b"mp4")

        import roast_app.material as rm
        saved = rm.assemble
        try:
            rm.assemble = lambda clips, segments, output, ffmpeg, work, **kw: (
                Path(output).write_bytes(b"material"))
            with tempfile.TemporaryDirectory() as tmp:
                result = produce_material(
                    FakeApi(), roster[0], roster, scan, tmp,
                    recorder=fake_record, ffmpeg="ffmpeg",
                    ffprobe="ffprobe", now=1700000000, test_mode=True)
                self.assertEqual(len(recorded), 1)
                self.assertEqual(result["segments"], 1)
                self.assertTrue(result["test_mode"])
                self.assertTrue(
                    Path(result["folder"]).name.endswith("_roast_test"))
                self.assertIn("_roast_test_material.mp4",
                              result["material"])
                doc = json.loads(
                    Path(result["events"]).read_text(encoding="utf-8"))
                self.assertTrue(doc["test_mode"])
                self.assertEqual(len(doc["segments"]), 1)
                # Totals cover only the filmed first segment.
                self.assertEqual(
                    sum(doc["totals"].values()), len(doc["scenes"]))
        finally:
            rm.assemble = saved

    def test_no_scan_fails_loudly(self):
        roster = players()
        with self.assertRaises(RoastMaterialError):
            produce_material(FakeApi(), roster[0], roster, None, "/tmp",
                             ffmpeg="ffmpeg", ffprobe="ffprobe")


if __name__ == "__main__":
    unittest.main()
