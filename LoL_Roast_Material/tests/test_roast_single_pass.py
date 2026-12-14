# -*- coding: utf-8 -*-
"""Single-pass full material: scan while filming, one playback.

Aimin (2026-12-14): the first scan and the recording must
happen together with the camera locked on the selected
character; scan results go into the events JSON.  No
scan-then-film two-pass playback.

Run: python3 -m unittest tests.test_roast_single_pass
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_APP))

from roast_app import material as M
from roast_app.replay_api import Player, ScanCollector

EVENTS = [
    {"EventName": "ChampionKill", "EventID": 1,
     "EventTime": 100.0, "KillerName": "Aimin",
     "VictimName": "foe", "Assisters": []},
    {"EventName": "DragonKill", "EventID": 2,
     "EventTime": 380.0, "KillerName": "Aimin"},
]


def roster():
    return [
        Player(name="Aimin", champion="カリスタ",
               champion_raw="Kalista", team="ORDER",
               selection_name="Aimin", game_name="Aimin"),
        Player(name="foe", champion="カイ＝サ",
               champion_raw="Kaisa", team="CHAOS",
               selection_name="foe", game_name="foe"),
    ]


class FakeApi:
    """Replay API stub: events visible while 'filming'."""

    def __init__(self, length=400.0, events=None):
        self.length = length
        self.events = list(EVENTS if events is None else events)
        self.time = 0.0
        self.render_calls = []
        self.render_state = dict(M.HUD_FIELDS)

    def playback(self):
        return {"length": self.length, "time": self.time,
                "paused": True, "seeking": False}

    def set_playback(self, **kw):
        if "time" in kw:
            self.time = float(kw["time"])

    def set_render(self, **kw):
        self.render_calls.append(kw)
        self.render_state.update(kw)

    def render(self):
        return dict(self.render_state)

    def eventdata(self):
        return [dict(e) for e in self.events
                if e["EventTime"] <= max(self.time, 0.0) + 180.0]

    def playerlist(self):
        return [{"summonerName": "Aimin",
                 "championName": "カリスタ", "team": "ORDER",
                 "level": 9, "isDead": False, "items": [],
                 "scores": {"kills": 1, "deaths": 0,
                            "assists": 0, "creepScore": 100,
                            "wardScore": 2.0}}]

    def activeplayer(self):
        return {"summonerName": "Aimin", "currentGold": 500.0}

    def gamestats(self):
        return {"gameTime": self.time}


class CollectorTest(unittest.TestCase):
    def test_poll_collects_events_and_timeline(self):
        api = FakeApi()
        collector = ScanCollector()
        api.time = 400.0
        seen = collector.poll(api)
        self.assertEqual(seen, 400.0)
        self.assertEqual(len(collector.collected), 2)
        self.assertEqual(len(collector.timeline), 1)
        self.assertTrue(collector.coverage_ok(400.0))
        result = collector.finish(400.0)
        self.assertTrue(result.complete)
        self.assertEqual(result.total_events, 2)

    def test_coverage_fails_when_feed_never_advanced(self):
        api = FakeApi(events=[])
        collector = ScanCollector()
        collector.poll(api, 0.0)
        self.assertFalse(collector.coverage_ok(400.0))

    def test_poll_never_raises(self):
        class Broken:
            def eventdata(self):
                raise RuntimeError("boom")
        collector = ScanCollector()
        self.assertEqual(collector.poll(Broken(), 10.0), 10.0)
        self.assertTrue(collector.poll_errors)


class ProduceFullSinglePassTest(unittest.TestCase):
    def _run(self, api, recorder):
        players = roster()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(M, "find_ffmpeg_tools",
                                  return_value=("ffmpeg",
                                                "ffprobe")), \
                mock.patch.object(
                    M, "detect_encoder_report",
                    return_value=("libx264", "test", None)), \
                mock.patch.object(
                    M, "assemble",
                    side_effect=lambda clips, segs, out, *a, **k:
                    Path(out).write_bytes(b"joined")), \
                mock.patch.object(M, "verify_clip_not_black",
                                  return_value=100.0):
            result = M.produce_full_material(
                api, players[0], players, None, tmp,
                recorder=recorder, capture_speed=8.0,
                chunk_seconds=180.0, now=1700000000)
            doc = json.loads(Path(result["events"]).read_text(
                encoding="utf-8"))
            return result, doc

    def test_scan_and_film_in_one_pass_json_recorded(self):
        api = FakeApi()
        filmed = []

        def recorder(api_, player, segment, clip, progress, stop):
            # Filming advances the replay clock; the collector
            # polls during this same pass (no pre-scan).
            api_.time = segment["end"]
            filmed.append((segment["start"], segment["end"]))
            Path(clip).write_bytes(b"fake")

        result, doc = self._run(api, recorder)
        self.assertEqual(filmed, [(0.0, 180.0), (180.0, 360.0),
                                  (360.0, 400.0)])
        self.assertTrue(result["single_pass"])
        self.assertEqual(result["kills"], 1)
        # Scan results recorded in the events JSON.
        self.assertEqual(len(doc["scan_events"]), 2)
        self.assertTrue(doc["timeline"])
        self.assertEqual(doc["scenes"][0]["video_time"], 100.0)
        self.assertTrue(result["scan_result"].complete)

    def test_empty_feed_falls_back_to_standalone_scan(self):
        api = FakeApi(events=[])
        logs = []

        def recorder(api_, player, segment, clip, progress, stop):
            api_.time = segment["end"]
            Path(clip).write_bytes(b"fake")

        from roast_app.replay_api import ScanResult
        fake_scan = ScanResult(events=list(EVENTS), length=400.0,
                               complete=True, total_events=2)
        with mock.patch("roast_app.replay_api.scan_match",
                        return_value=fake_scan) as scan_mock:
            players = roster()
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(
                        M, "find_ffmpeg_tools",
                        return_value=("ffmpeg", "ffprobe")), \
                    mock.patch.object(
                        M, "detect_encoder_report",
                        return_value=("libx264", "test", None)), \
                    mock.patch.object(
                        M, "assemble",
                        side_effect=lambda c, s, out, *a, **k:
                        Path(out).write_bytes(b"joined")), \
                    mock.patch.object(M, "verify_clip_not_black",
                                      return_value=100.0):
                result = M.produce_full_material(
                    api, players[0], players, None, tmp,
                    recorder=recorder, capture_speed=8.0,
                    chunk_seconds=180.0, now=1700000000,
                    progress=logs.append)
        scan_mock.assert_called_once()
        self.assertEqual(result["kills"], 1)
        self.assertTrue(any("同時スキャン" in line
                            for line in logs))


class CameraLockBeforeFilmingTest(unittest.TestCase):
    def test_selected_character_locked_before_first_chunk(self):
        api = FakeApi()
        players = roster()
        order = []

        def fake_film(api_, player, segment, clip, *a, **k):
            order.append(("film", segment["start"],
                          api_.render_state.get("selectionName"),
                          api_.render_state.get("cameraMode")))
            api_.time = segment["end"]
            if k.get("on_poll") is not None:
                k["on_poll"](segment["end"])
            Path(clip).write_bytes(b"fake")
            return "test"

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(M, "find_ffmpeg_tools",
                                  return_value=("ffmpeg",
                                                "ffprobe")), \
                mock.patch.object(
                    M, "detect_encoder_report",
                    return_value=("libx264", "test", None)), \
                mock.patch.object(M, "film_segment",
                                  side_effect=fake_film), \
                mock.patch.object(
                    M, "assemble",
                    side_effect=lambda c, s, out, *a, **k:
                    Path(out).write_bytes(b"joined")), \
                mock.patch.object(M, "verify_clip_not_black",
                                  return_value=100.0):
            result = M.produce_full_material(
                api, players[0], players, None, tmp,
                capture_speed=8.0, chunk_seconds=180.0,
                now=1700000000)
        self.assertTrue(result["single_pass"])
        # Camera was locked on the selected character (Aimin,
        # fps attach) before the first chunk was filmed.
        self.assertEqual(order[0], ("film", 0.0, "Aimin", "fps"))
        self.assertEqual(result["kills"], 1)


class DesktopSinglePassWiringTest(unittest.TestCase):
    def test_full_create_skips_pre_scan(self):
        src = (_APP / "roast_app" / "desktop.py").read_text(
            encoding="utf-8")
        self.assertIn("スキャンと録画を同時に行います", src)
        self.assertIn("選択キャラにカメラ固定", src)
        self.assertIn("produce_full_material(", src)


if __name__ == "__main__":
    unittest.main()
