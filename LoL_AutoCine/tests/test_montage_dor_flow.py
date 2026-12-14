"""Tests for dor.gg recording JSON import core (dor_flow + sync_method).

New test file for dor-json-design.md steps 1-2. Existing
tests/test_montage_*.py files are NOT edited (test-file policy,
2026-12-09). All fixtures are synthetic: same shape as the real dor.gg
files, but no real player names, ids or match data.

* parse/validate TotalEvents + ClipEvents, roster, auto-selection
* all ChampionKills -> AC_MONTAGE_EVENT_EXPORT_V1 (scan_rows accepts)
* offset = recording duration - Full.clipEndTime, slope-1 anchors
* duplicate tag-less names / broken JSON / mismatched recording stop
* warnings: early recording end, late recording start, assist diff,
  unknown app version; extreme offset needs confirmation
* checkbox exclusion ids; capture forbidden on the dor path
* prepare() records sync_method="DOR_JSON" with the offset

Run from the staging root:
    python3 tests/test_montage_dor_flow.py
    python3 -m unittest discover -s tests -v
"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, project
from montage_studio.dor_flow import (
    DorFlow, compute_sync, ensure_capture_allowed, export_path,
    write_export,
)
from montage_studio.planner import FPS, PlanError
from montage_studio.project import scan_rows

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}


def total_events():
    return {
        "playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
        "totalEvents": [
            {"EventID": 0, "EventName": "GameStart", "EventTime": 0.02},
            {"EventID": 1, "EventName": "MinionsSpawning",
             "EventTime": 30.0},
            {"EventID": 2, "EventName": "ChampionKill", "EventTime": 100.0,
             "KillerName": "Ben", "VictimName": "Fay",
             "Assisters": ["Aki"]},
            {"EventID": 3, "EventName": "ChampionKill", "EventTime": 200.0,
             "KillerName": "Aki", "VictimName": "Fay",
             "Assisters": ["Ben"]},
            {"EventID": 4, "EventName": "ChampionKill", "EventTime": 205.0,
             "KillerName": "Aki", "VictimName": "Gil", "Assisters": []},
            {"EventID": 5, "EventName": "ChampionKill", "EventTime": 300.0,
             "KillerName": "Hal", "VictimName": "Aki", "Assisters": []},
            {"EventID": 6, "EventName": "ChampionKill", "EventTime": 400.0,
             "KillerName": "Cho", "VictimName": "Ivy", "Assisters": []},
            {"EventID": 7, "EventName": "GameEnd", "EventTime": 600.0,
             "Result": "Win"},
        ],
        "playerPuuidMap": {"Aki#001": "synthetic-id-not-a-real-puuid"},
    }


def clip_events():
    return {
        "2026-01-01 10-00-00.mp4": {
            "clipData": {"eventType": "Full", "clipEndTime": 602.5},
            "eventData": [],
        },
        "DOR 2026-01-01 10-03-30.mp4": {
            "clipData": {"eventType": "Kill", "recOffsetSec": 180.0,
                         "clipEndTime": 205.5},
            "eventData": [
                {"EventID": 3, "EventName": "ChampionKill",
                 "EventTime": 200.0, "KillerName": "Ahri",
                 "VictimName": "Fiora", "Assisters": ["Brand"]},
            ],
        },
        "basicGameData": {
            "summonerName": "Aki#001", "champion": "Ahri",
            "matchId": 12345, "appVersion": "1.9.4",
            "gameMode": "CLASSIC", "queueId": 400,
        },
    }


# Full clipEndTime 602.5 + offset 8.5 = recording duration 611.0.
DURATION = 611.0


class DorFlowTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.recording = self.root / "2026-01-01 10-00-00.mp4"
        self.recording.write_bytes(b"")
        self.total_path = self.root / "TotalEvents.json"
        self.clip_path = self.root / "ClipEvents.json"

    def _write(self, total=None, clip=None):
        self.total_path.write_text(
            json.dumps(total if total is not None else total_events()),
            encoding="utf-8")
        self.clip_path.write_text(
            json.dumps(clip if clip is not None else clip_events()),
            encoding="utf-8")

    def _load(self, total=None, clip=None, duration=DURATION,
              recording=None):
        self._write(total, clip)
        flow = DorFlow()
        flow.load(recording or self.recording, self.total_path,
                  self.clip_path, duration)
        return flow


class LoadAndConvertTests(DorFlowTestCase):
    def test_load_roster_auto_select_and_offset(self):
        flow = self._load()
        self.assertEqual(len(flow.players), 10)
        self.assertEqual(flow.players[0].label(), "[BLUE] Ahri  -  Aki")
        self.assertEqual(flow.players[-1].team, "CHAOS")
        self.assertTrue(flow.auto_selected)
        self.assertEqual(flow.selected.name, "Aki")
        self.assertEqual(flow.target_side(), "BLUE")
        self.assertAlmostEqual(flow.offset, 8.5)
        self.assertEqual(flow.anchors, {"match0": 0.0, "video0": 8.5,
                                        "match1": 602.5, "video1": 611.0})
        self.assertEqual(flow.sync_project_fields(),
                         {"sync": flow.anchors, "sync_method": "DOR_JSON"})
        self.assertEqual(flow.warnings, [])

    def test_aliases_are_name_and_riot_id_only(self):
        flow = self._load()
        self.assertEqual(flow.player_aliases(), ["Aki", "Aki#001"])
        self.assertNotIn("ahri", flow.selected.aliases())

    def test_export_holds_all_kills_and_scan_rows_accepts(self):
        flow = self._load()
        export = flow.export
        self.assertEqual(export["schema"], "AC_MONTAGE_EVENT_EXPORT_V1")
        self.assertTrue(export["complete"])
        self.assertEqual(export["length"], 600.0)
        self.assertEqual([e["event_id"] for e in export["events"]],
                         [2, 3, 4, 5, 6])
        self.assertEqual(export["events"][1],
                         {"event_id": 3, "time": 200.0, "killer": "Aki",
                          "victim": "Fay", "assisters": ["Ben"]})
        self.assertEqual(export["sync_offset_seconds"], 8.5)
        self.assertEqual(len(scan_rows(export)), 5)
        # The puuid map is never copied into the export.
        self.assertNotIn("synthetic-id", json.dumps(export))

    def test_write_export_atomic_beside_recording(self):
        flow = self._load()
        dest = export_path(self.recording)
        self.assertEqual(dest.name,
                         "2026-01-01 10-00-00.dor-events.json")
        write_export(flow.export, dest)
        written = json.loads(dest.read_text(encoding="utf-8"))
        self.assertEqual(written["events"], flow.export["events"])
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_load_from_recording_auto_detects_json(self):
        self._write()
        flow = DorFlow().load_from_recording(self.recording, DURATION)
        self.assertEqual(flow.selected.name, "Aki")

    def test_filtered_kills_multikill_and_assists(self):
        flow = self._load()
        kills = flow.filtered_kills()
        self.assertEqual([k.event_id for k in kills], [3, 4])
        self.assertEqual([k.multikill for k in kills], [1, 2])
        flow.set_include_assists(True)
        kills = flow.filtered_kills()
        self.assertEqual([(k.event_id, k.role) for k in kills],
                         [(2, "assist"), (3, "kill"), (4, "kill")])

    def test_checkbox_exclusion_ids_export_stays_full(self):
        flow = self._load()
        flow.set_checked(4, False)
        self.assertEqual(flow.excluded_event_ids(), [4])
        self.assertEqual([k.event_id for k in flow.checked_kills()], [3])
        self.assertEqual(len(flow.export["events"]), 5)

    def test_reselect_resets_checkboxes(self):
        flow = self._load()
        flow.set_checked(3, False)
        ben = [p for p in flow.players if p.name == "Ben"][0]
        text = flow.select_player(ben)
        self.assertEqual(text, "Ben, Ben#002")
        self.assertFalse(flow.auto_selected)
        self.assertEqual(flow.excluded_event_ids(), [])
        self.assertEqual([k.event_id for k in flow.filtered_kills()], [2])

    def test_zero_kill_target_fails_loudly(self):
        flow = self._load()
        eli = [p for p in flow.players if p.name == "Eli"][0]
        flow.select_player(eli)
        with self.assertRaises(PlanError):
            flow.filtered_kills()
        self.assertEqual(flow.excluded_event_ids(), [])


class SyncMathTests(unittest.TestCase):
    def test_positive_offset_anchors(self):
        offset, sync, anchors = compute_sync(973.0, 964.1643540039063)
        self.assertAlmostEqual(offset, 8.835646, places=6)
        self.assertEqual(anchors["match0"], 0.0)
        self.assertAlmostEqual(anchors["video0"], offset)
        self.assertAlmostEqual(sync.to_video(472.15), 472.15 + offset)

    def test_negative_offset_anchors(self):
        # Recording started 20s after match start, stopped at match 600.
        offset, sync, anchors = compute_sync(580.0, 600.0)
        self.assertEqual(offset, -20.0)
        self.assertEqual(anchors, {"match0": 20.0, "video0": 0.0,
                                   "match1": 600.0, "video1": 580.0})
        self.assertEqual(sync.to_video(200.0), 180.0)

    def test_frame_quantized_end_anchor(self):
        _offset, _sync, anchors = compute_sync(611.016, 602.5)
        self.assertLessEqual(anchors["video1"], 611.016)
        self.assertAlmostEqual(anchors["video1"] * FPS,
                               round(anchors["video1"] * FPS))

    def test_too_short_recording_stops(self):
        with self.assertRaises(PlanError):
            compute_sync(4.0, 3.0)
        with self.assertRaises(PlanError):
            compute_sync(float("nan"), 3.0)


class FailureTests(DorFlowTestCase):
    def test_missing_json_stops(self):
        flow = DorFlow()
        with self.assertRaises(PlanError):
            flow.load_from_recording(self.recording, DURATION)

    def test_broken_json_stops(self):
        self.total_path.write_text("{not json", encoding="utf-8")
        self.clip_path.write_text(json.dumps(clip_events()),
                                  encoding="utf-8")
        with self.assertRaises(PlanError):
            DorFlow().load(self.recording, self.total_path,
                           self.clip_path, DURATION)

    def test_recording_filename_mismatch_stops(self):
        # Plausible offset: loads with a warning, but production is
        # gated until the user confirms it is the same match.
        other = self.root / "other-match.mp4"
        other.write_bytes(b"")
        flow = self._load(recording=other)
        self.assertTrue(flow.needs_filename_confirmation)
        with self.assertRaises(PlanError):
            flow.ensure_producible()
        flow.ensure_producible(filename_confirmed=True)

    def test_missing_or_multiple_full_stops(self):
        # fix65: missing Full still stops (no sync possible);
        # multiple Full loads with a warning, longest wins.
        clip = clip_events()
        del clip["2026-01-01 10-00-00.mp4"]
        with self.assertRaises(PlanError):
            self._load(clip=clip)
        clip = clip_events()
        clip["copy.mp4"] = {"clipData": {"eventType": "Full",
                                         "clipEndTime": 602.5},
                            "eventData": []}
        flow = self._load(clip=clip)
        self.assertTrue(any("Full" in w for w in flow.warnings),
                        flow.warnings)

    def test_missing_game_end_stops(self):
        # No GameEnd: match length falls back to gameDuration /
        # clipEndTime and the load succeeds with a warning.
        total = total_events()
        total["totalEvents"] = [e for e in total["totalEvents"]
                                if e["EventName"] != "GameEnd"]
        flow = self._load(total=total)
        self.assertTrue(any("GameEnd" in w for w in flow.warnings),
                        flow.warnings)

    def test_duplicate_tagless_name_stops(self):
        total = total_events()
        total["playerList"]["CHAOS"]["Aki#999"] = "Jax"
        del total["playerList"]["CHAOS"]["Jay#010"]
        with self.assertRaises(PlanError):
            self._load(total=total)

    def test_unknown_participant_and_duplicate_id_stop(self):
        total = total_events()
        total["totalEvents"][3]["KillerName"] = "Stranger"
        with self.assertRaises(PlanError):
            self._load(total=total)
        total = total_events()
        total["totalEvents"][4]["EventID"] = 3
        with self.assertRaises(PlanError):
            self._load(total=total)

    def test_basic_game_data_mismatch_stops(self):
        # fix65: basicGameData mismatch is a warning, not a stop.
        # Unknown summoner -> manual pick; champion spelling diff
        # -> summoner identity wins.
        clip = clip_events()
        clip["basicGameData"]["summonerName"] = "Zed#000"
        flow = self._load(clip=clip)
        self.assertIsNone(flow.selected)
        clip = clip_events()
        clip["basicGameData"]["champion"] = "Brand"
        flow = self._load(clip=clip)
        self.assertEqual(flow.selected.name, "Aki")

    def test_highlight_event_mismatch_stops(self):
        # fix65: a single unknown highlight EventID / champion-name
        # diff loads with a warning (TotalEvents is the truth);
        # a wholly non-matching pair still stops (fix65 tests).
        clip = clip_events()
        clip["DOR 2026-01-01 10-03-30.mp4"]["eventData"][0]["EventID"] = 99
        flow = self._load(clip=clip)
        self.assertTrue(any("全体イベントにありません" in w
                            for w in flow.warnings), flow.warnings)
        clip = clip_events()
        clip["DOR 2026-01-01 10-03-30.mp4"]["eventData"][0][
            "KillerName"] = "Brand"
        flow = self._load(clip=clip)
        self.assertTrue(any("チャンピオン名" in w
                            for w in flow.warnings), flow.warnings)

    def test_no_basic_game_data_means_manual_pick(self):
        clip = clip_events()
        del clip["basicGameData"]
        flow = self._load(clip=clip)
        self.assertIsNone(flow.selected)
        self.assertEqual(flow.filtered_kills(), [])
        with self.assertRaises(PlanError):
            flow.ensure_producible()


class WarningTests(DorFlowTestCase):
    def test_assist_difference_is_warning_only(self):
        clip = clip_events()
        clip["DOR 2026-01-01 10-03-30.mp4"]["eventData"][0][
            "Assisters"] = []
        flow = self._load(clip=clip)
        self.assertTrue(any("アシスト" in w for w in flow.warnings))

    def test_unknown_app_version_warns(self):
        clip = clip_events()
        clip["basicGameData"]["appVersion"] = "9.9.9"
        flow = self._load(clip=clip)
        self.assertTrue(any("バージョン" in w for w in flow.warnings))

    def test_recording_ended_before_game_end_warns(self):
        clip = clip_events()
        clip["2026-01-01 10-00-00.mp4"]["clipData"]["clipEndTime"] = 350.0
        # Highlight ends at 205.5 < 350, still consistent.
        flow = self._load(clip=clip, duration=358.5)
        self.assertTrue(any("試合終了前" in w for w in flow.warnings))
        # Aki's kills at 200/205 are inside [0, 350]: producible.
        warnings = flow.ensure_producible()
        self.assertTrue(warnings)

    def test_late_recording_start_out_of_range_kills(self):
        # Offset -250: recording covers match time [250, 602.5].
        flow = self._load(duration=352.5)
        self.assertTrue(any("録画開始" in w for w in flow.warnings))
        self.assertEqual([k.event_id for k in flow.out_of_range_kills()],
                         [3, 4])
        with self.assertRaises(PlanError):
            flow.ensure_producible()

    def test_extreme_offset_needs_confirmation(self):
        flow = self._load(duration=602.5 + 300.0)
        self.assertTrue(flow.needs_offset_confirmation)
        with self.assertRaises(PlanError):
            flow.ensure_producible()
        flow.ensure_producible(offset_confirmed=True)

    def test_all_checked_out_stops(self):
        flow = self._load()
        flow.set_checked(3, False)
        flow.set_checked(4, False)
        with self.assertRaises(PlanError):
            flow.ensure_producible()


class CaptureGuardTests(unittest.TestCase):
    def test_capture_forbidden_on_dor_path(self):
        ensure_capture_allowed("off")
        ensure_capture_allowed(None)
        ensure_capture_allowed("")
        with self.assertRaises(PlanError):
            ensure_capture_allowed("both")
        flow = DorFlow()
        with self.assertRaises(PlanError):
            flow.ensure_capture_allowed("target")


class PrepareSyncMethodTests(DorFlowTestCase):
    def test_prepare_records_dor_json_method_and_offset(self):
        flow = self._load()
        dest = write_export(flow.export, export_path(self.recording))
        music = self.root / "bgm.mp3"
        music.write_bytes(b"")
        probe = {"streams": [
                     {"codec_type": "video", "duration": str(DURATION)},
                     {"codec_type": "audio", "duration": str(DURATION)}],
                 "format": {"duration": str(DURATION)}}
        proj = {"schema": "AC_MONTAGE_PROJECT_V1", "input_mode": "both",
                "recording": str(self.recording), "music": str(music),
                "events_json": str(dest),
                "player_aliases": flow.player_aliases(),
                "music_start": 0,
                "beats": [0.5 * i for i in range(240)]}
        proj.update(flow.sync_project_fields())
        with patch.object(media, "tools",
                          return_value=("ffmpeg", "ffprobe")), \
                patch.object(media, "probe", return_value=probe):
            _video, _info, plan, _ffmpeg, _ffprobe, _style = \
                project.prepare(proj)
        self.assertEqual(plan["sync_analysis"]["method"], "DOR_JSON")
        self.assertAlmostEqual(
            plan["sync_analysis"]["sync_offset_seconds"], 8.5)
        self.assertEqual(
            plan["sync_analysis"]["match_identity"],
            "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED")
        # Kill at match 200s lands at recording frame (200 + 8.5) * 60.
        frames = {event["id"]: event["source_frame"]
                  for shot in plan["shots"] for event in shot["events"]}
        self.assertEqual(frames["3"], round((200.0 + 8.5) * FPS))


if __name__ == "__main__":
    unittest.main()
