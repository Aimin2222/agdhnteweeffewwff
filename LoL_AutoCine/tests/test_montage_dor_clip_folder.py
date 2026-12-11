"""dor.gg folder + clip material mode (dor-clip-folder-design.md).

Synthetic folder/JSON/videos only; no real player names.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.dor_clips import (apply_clip_sources, assign_clips,
                                     build_clips, parse_replay_offsets)
from montage_studio.dor_flow import DorFlow
from montage_studio.planner import FPS, PlanError

ORDER = {f"P{i}#00{i}": f"Champ{i}" for i in range(5)}
CHAOS = {f"Q{i}#10{i}": f"Enemy{i}" for i in range(5)}


def total_events():
    return {
        "playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
        "totalEvents": [
            {"EventID": 0, "EventName": "GameStart", "EventTime": 0.02},
            {"EventID": 1, "EventName": "ChampionKill", "EventTime": 100.0,
             "KillerName": "P0", "VictimName": "Q0", "Assisters": []},
            {"EventID": 2, "EventName": "ChampionKill", "EventTime": 200.0,
             "KillerName": "P0", "VictimName": "Q1", "Assisters": []},
            {"EventID": 3, "EventName": "ChampionKill", "EventTime": 300.0,
             "KillerName": "P0", "VictimName": "Q2", "Assisters": []},
            {"EventID": 4, "EventName": "GameEnd", "EventTime": 400.0},
        ],
    }


def clip_events(with_full=True):
    data = {
        "DOR clip1.mp4": {
            "clipData": {"eventType": "Kill", "recOffsetSec": 95.0,
                         "clipEndTime": 105.5},
            "eventData": [{"EventID": 1, "EventName": "ChampionKill",
                           "EventTime": 100.0, "KillerName": "Champ0",
                           "VictimName": "Enemy0", "Assisters": []}],
        },
        "basicGameData": {"summonerName": "P0#000", "champion": "Champ0",
                          "gameDuration": 400.0},
    }
    if with_full:
        data["full.mp4"] = {"clipData": {"eventType": "Full",
                                         "clipEndTime": 405.0}}
    else:
        data["full.mp4"] = {"clipData": {"eventType": "Full",
                                         "clipEndTime": 405.0}}
    return data


def make_video(path, seconds=12, audio=True, color="red"):
    args = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"color={color}:s=320x180:r=60:d={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i",
                 f"sine=frequency=440:d={seconds}"]
    args += ["-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac"]
    args.append(str(path))
    subprocess.run(args, check=True)


class FolderLoadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, with_full=True, with_offsets=True, clip=True):
        (self.folder / "TotalEvents.json").write_text(
            json.dumps(total_events()), encoding="utf-8")
        (self.folder / "ClipEvents.json").write_text(
            json.dumps(clip_events(with_full)), encoding="utf-8")
        if with_offsets:
            (self.folder / "ReplayOffsets.json").write_text(json.dumps(
                {"DOR clip1.mp4": {"offsetSec": 93.94}}), encoding="utf-8")
        if clip:
            (self.folder / "DOR clip1.mp4").write_bytes(b"x")
        if with_full:
            (self.folder / "full.mp4").write_bytes(b"x")

    def test_folder_load_auto_select_and_assignments(self):
        self._write()
        flow = DorFlow().load_folder(self.folder, lambda p: 415.0 if 'full' in str(p) else 11.56)
        self.assertEqual(flow.selected.name, "P0")
        self.assertTrue(flow.auto_selected)
        self.assertEqual(flow.clip_status(1)[0], "clip_main")
        self.assertEqual(flow.clip_status(2)[0], "full_recording")
        self.assertEqual(flow.clips[0]["sync_basis"], "offsetSec")
        self.assertAlmostEqual(flow.clips[0]["start_match"], 93.94)
        spec = flow.clip_spec()
        self.assertIsNotNone(spec["full"])
        self.assertEqual(len(spec["clips"]), 1)

    def test_folder_without_full_or_offsets(self):
        self._write(with_full=False, with_offsets=False)
        flow = DorFlow().load_folder(self.folder, lambda p: 12.0)
        self.assertIsNone(flow.full_recording_path)
        self.assertEqual(flow.clip_status(1)[0], "clip_main")
        self.assertEqual(flow.clip_status(2)[0], "no_material")
        self.assertEqual(flow.clips[0]["sync_basis"], "recOffsetSec")
        self.assertTrue(any("ReplayOffsets" in w for w in flow.warnings))

    def test_folder_missing_json_stops(self):
        with self.assertRaises(PlanError):
            DorFlow().load_folder(self.folder, lambda p: 1.0)


class AssignmentTests(unittest.TestCase):
    def test_interval_and_object_and_missing_file(self):
        highlights = [
            ("a.mp4", "Kill", 95.0, 105.0, [1]),
            ("b.mp4", "Object", 195.0, 205.0, []),
            ("gone.mp4", "Kill", 295.0, 305.0, [3]),
        ]
        import tempfile as tf
        with tf.TemporaryDirectory() as tmp:
            Path(tmp, "a.mp4").write_bytes(b"x")
            Path(tmp, "b.mp4").write_bytes(b"x")
            clips = build_clips(highlights, {}, tmp)
        rows = [{"event_id": i, "time": t}
                for i, t in ((1, 100.0), (2, 200.0), (3, 300.0))]
        result = assign_clips(rows, clips, full_available=False)
        self.assertEqual(result[1]["state"], "clip_main")
        self.assertEqual(result[2]["state"], "clip_interval")
        self.assertEqual(result[3]["state"], "no_material")

    def test_parse_offsets_tolerant(self):
        self.assertEqual(parse_replay_offsets({"a": {"offsetSec": 1.5},
                                               "b": {"x": 1}}),
                         {"a": 1.5})
        self.assertEqual(parse_replay_offsets("junk"), {})


def virtual_plan():
    def shot(sid, t):
        start = int((t - 2.0) * FPS)
        end = int((t + 1.6) * FPS)
        return {"shot_id": sid, "source_start": start, "source_end": end,
                "output_start": 0, "output_end": end - start,
                "anchor_event": str(int(t // 100)),
                "anchor_output": int(t * FPS) - start,
                "events": [{"id": str(int(t // 100)), "role": "kill",
                            "match_time": t,
                            "source_frame": int(t * FPS),
                            "output_frame": int(t * FPS) - start}],
                "camera": {}, "grade": 0.3}
    shots = [shot("shot-001", 100.0), shot("shot-002", 200.0),
             shot("shot-003", 300.0)]
    cursor = 0
    for s in shots:
        length = s["output_end"] - s["output_start"]
        s["output_start"] = cursor
        s["output_end"] = cursor + length
        s["anchor_output"] += cursor
        s["events"][0]["output_frame"] += cursor
        cursor += length
    return {"schema": "AC_MONTAGE_PLAN_V1", "fps": FPS, "shots": shots,
            "duration_frames": cursor, "beat_frames": [], "warnings": []}


class ApplySourcesTests(unittest.TestCase):
    def test_clip_full_and_drop(self):
        plan = virtual_plan()
        spec = {
            "clips": [{"filename": "a.mp4", "path": "/x/a.mp4",
                       "event_type": "Kill", "rec_offset": 95.0,
                       "clip_end": 105.5, "start_match": 93.94,
                       "sync_basis": "offsetSec", "event_ids": [1],
                       "file_exists": True, "duration": 11.56}],
            "full": {"path": "/x/full.mp4", "offset": 10.0,
                     "match_lo": 0.0, "match_hi": 400.0},
            "assignments": {"1": {"state": "clip_main", "clip": "a.mp4"}},
        }
        dropped = apply_clip_sources(plan, spec)
        self.assertEqual(dropped, [])
        self.assertEqual(plan["shots"][0]["source_kind"], "clip")
        self.assertEqual(plan["shots"][0]["sync_basis"], "offsetSec")
        # Kill at 100, clip starts 93.94: local frame ~363.6
        self.assertAlmostEqual(
            plan["shots"][0]["events"][0]["source_frame"],
            round((100 - 93.94) * FPS), delta=1)
        self.assertEqual(plan["shots"][1]["source_kind"], "full")
        # Full local: match + offset
        self.assertAlmostEqual(
            plan["shots"][1]["events"][0]["source_frame"],
            round(210 * FPS), delta=1)
        # Gapless output
        cursor = 0
        for s in plan["shots"]:
            self.assertEqual(s["output_start"], cursor)
            cursor = s["output_end"]
        self.assertEqual(plan["duration_frames"], cursor)

    def test_no_material_drops_and_short_clip_clamps(self):
        plan = virtual_plan()
        spec = {
            "clips": [{"filename": "a.mp4", "path": "/x/a.mp4",
                       "event_type": "Kill", "rec_offset": 99.0,
                       "clip_end": 102.0, "start_match": 98.0,
                       "sync_basis": "offsetSec", "event_ids": [1],
                       "file_exists": True, "duration": 4.0}],
            "full": None,
            "assignments": {"1": {"state": "clip_main", "clip": "a.mp4"}},
        }
        dropped = apply_clip_sources(plan, spec)
        self.assertEqual(len(dropped), 2)
        self.assertEqual(len(plan["shots"]), 1)
        shot = plan["shots"][0]
        # Planned 98..101.6 fits the clip range 98..102; head is
        # clamped to the clip start, kill protection intact.
        self.assertEqual(shot["source_start"], 0)
        self.assertEqual(shot["source_end"], int(3.6 * FPS))


class ProduceIntegrationTests(unittest.TestCase):
    def test_produce_from_clips_without_audio(self):
        from montage_studio.production import produce
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "dor"
            folder.mkdir()
            (folder / "TotalEvents.json").write_text(
                json.dumps(total_events()), encoding="utf-8")
            (folder / "ClipEvents.json").write_text(
                json.dumps(clip_events()), encoding="utf-8")
            (folder / "ReplayOffsets.json").write_text(json.dumps(
                {"DOR clip1.mp4": {"offsetSec": 93.94}}),
                encoding="utf-8")
            make_video(folder / "DOR clip1.mp4", 12, audio=False)
            # No full recording file: clips only.
            from montage_studio import media
            _ff, ffprobe = media.tools()
            flow = DorFlow().load_folder(
                folder,
                lambda p: media.duration(
                    media.probe(p, ffprobe), "video"))
            export = folder / "events.dor-events.json"
            export.write_text(json.dumps(flow.export), encoding="utf-8")
            music = Path(tmp) / "music.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "sine=frequency=220:d=30", str(music)], check=True)
            project = {
                "schema": "AC_MONTAGE_PROJECT_V1",
                "recording": flow.recording_path,
                "music": str(music),
                "events_json": str(export),
                "player_aliases": flow.player_aliases(),
                "sync": flow.anchors,
                "sync_method": "DOR_JSON",
                "input_mode": "both",
                "beats": [0.5 * i for i in range(1, 40)],
                "music_start": 0.0,
                "music_duration": 20.0,
                "dor_clips": flow.clip_spec(),
            }
            out = Path(tmp) / "out.mp4"
            result = produce(project, str(out))
            self.assertTrue(out.is_file())
            plan = result["plan"]
            self.assertEqual(plan["dor_clips"]["clip_shots"], 1)
            self.assertEqual(plan["shots"][0]["source_kind"], "clip")


if __name__ == "__main__":
    unittest.main()


class DetectCurrentReplayTests(unittest.TestCase):
    class FakeApi:
        def __init__(self, playback):
            self._playback = playback

        def playback(self):
            if self._playback is None:
                raise RuntimeError("connection refused")
            return self._playback

        def close(self):
            pass

    def test_running_identified_by_game_id(self):
        from montage_studio.replay_flow import detect_current_replay
        found = detect_current_replay(
            api=self.FakeApi({"length": 961.9, "time": 10.0}),
            game_id=616559547,
            recent=[Path("/r/JP1-111.rofl"),
                    Path("/r/JP1-616559547.rofl")])
        self.assertTrue(found["running"])
        self.assertEqual(found["basis"], "lcu_game_id")
        self.assertTrue(found["rofl_path"].endswith("JP1-616559547.rofl"))

    def test_running_without_id_uses_latest_candidate(self):
        from montage_studio.replay_flow import detect_current_replay
        found = detect_current_replay(
            api=self.FakeApi({"length": 961.9}), game_id=0,
            recent=[Path("/r/JP1-222.rofl"), Path("/r/JP1-111.rofl")])
        self.assertTrue(found["running"])
        self.assertEqual(found["basis"], "latest_rofl")
        self.assertTrue(found["rofl_path"].endswith("JP1-222.rofl"))

    def test_not_running_latest_candidate_or_none(self):
        from montage_studio.replay_flow import detect_current_replay
        found = detect_current_replay(
            api=self.FakeApi(None), game_id=0,
            recent=[Path("/r/JP1-222.rofl")])
        self.assertFalse(found["running"])
        self.assertEqual(found["basis"], "latest_rofl")
        found = detect_current_replay(
            api=self.FakeApi(None), game_id=0, recent=[])
        self.assertIsNone(found["rofl_path"])
