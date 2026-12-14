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
sys.path.insert(0, str(_APP.parent / "LoL_AutoCine"))

from core.players import Player
from core.scanner import ScanResult
from roast_app.material import (
    RoastMaterialError, build_ass, events_document, extract_scenes,
    plan_segments, produce_material, scene_label)


def players():
    return [
        Player(0, "Aimin", "Aimin#JP1", "Aimin", "カリスタ", "CHAOS",
               "", "Kalista"),
        Player(1, "Ally", "Ally#JP1", "Ally", "リサンドラ", "CHAOS",
               "", "Lissandra"),
        Player(5, "Enemy1", "Enemy1#JP1", "Enemy1", "カイ＝サ", "ORDER",
               "", "Kaisa"),
        Player(6, "Enemy2", "Enemy2#JP1", "Enemy2", "スレッシュ",
               "ORDER", "", "Thresh"),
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
            Player(7, "Mirror", "Mirror#JP1", "Mirror", "カリスタ",
                   "ORDER", "", "Kalista")]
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

    def test_ass_labels_and_document(self):
        roster = players()
        scenes = extract_scenes(EVENTS, roster[0], roster)
        segments = plan_segments(scenes, match_length=1133.0)
        ass = build_ass(segments)
        self.assertIn("1:52 DEATH スレッシュ", ass)
        self.assertIn("ASSIST スレッシュ", ass)
        doc = events_document(scenes, segments, roster[0], 1133.0,
                              "x_roast_material.mp4")
        self.assertEqual(doc["totals"],
                         {"kills": 2, "deaths": 2, "assists": 1})
        self.assertEqual(doc["target"]["champion"], "カリスタ")
        self.assertIn("Claude", doc["note"])


class ProduceMaterialTest(unittest.TestCase):
    def test_produce_with_fake_recorder_and_ffmpeg(self):
        roster = players()
        scan = ScanResult(total_events=len(EVENTS), kills=[],
                          length=1133.0, complete=True,
                          events=list(EVENTS))
        recorded = []

        def fake_record(api, path, start, end, stop=None):
            recorded.append((start, end))
            Path(path).write_bytes(b"webm")
            return {}

        import roast_app.material as rm
        orig_probe = None
        # Patch probe/convert/prepare/assemble seams via module
        # attributes used inside produce_material imports.
        import montage_studio.game_recording as gr
        import montage_studio.live_capture as lc
        saved = (gr.probe_game_recording, gr.convert_game_recording,
                 lc._prepare_capture_state, lc._leave_paused,
                 rm.assemble)
        try:
            gr.probe_game_recording = lambda *a, **k: {
                "retime_required": False}
            gr.convert_game_recording = (
                lambda ffmpeg, src, dst, retime=False:
                Path(dst).write_bytes(b"mp4"))
            lc._prepare_capture_state = lambda *a, **k: None
            lc._leave_paused = lambda api: None
            rm.assemble = lambda clips, segments, output, ffmpeg, work, **kw: (
                Path(output).write_bytes(b"material"))
            with tempfile.TemporaryDirectory() as tmp:
                result = produce_material(
                    object(), roster[0], roster, scan, tmp,
                    recorder=fake_record, ffmpeg="ffmpeg",
                    ffprobe="ffprobe", now=1700000000)
                self.assertTrue(Path(result["material"]).is_file())
                doc = json.loads(
                    Path(result["events"]).read_text(encoding="utf-8"))
                self.assertEqual(doc["totals"]["deaths"], 2)
                self.assertEqual(result["segments"], 4)
                self.assertEqual(len(recorded), 4)
        finally:
            (gr.probe_game_recording, gr.convert_game_recording,
             lc._prepare_capture_state, lc._leave_paused,
             rm.assemble) = saved

    def test_no_scan_fails_loudly(self):
        roster = players()
        with self.assertRaises(RoastMaterialError):
            produce_material(object(), roster[0], roster, None, "/tmp",
                             ffmpeg="ffmpeg", ffprobe="ffprobe")


if __name__ == "__main__":
    unittest.main()
