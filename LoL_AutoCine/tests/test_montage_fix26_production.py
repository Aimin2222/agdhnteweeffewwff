"""fix26 班C (production) regression tests: items 8-15.

8. ffmpeg -n stale candidate adoption
9. production lock leftovers (dead holder takeover / live holder stop)
10. disk-space pre-check
11. filtergraph path escaping (drawtext fontfile)
12. dor JSON filename traversal
13. combined fingerprint includes JSON content hash
14. planner Tier C music cap / giant-shot cap
15. boundary values (nan/inf/empty) at major entrances

Synthetic data only; no real player names or identifiers.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, preview, production, project
from montage_studio.combined_flow import combined_fingerprint
from montage_studio.dor_clips import (build_clips, parse_replay_offsets,
                                      safe_folder_path,
                                      validate_dor_filename)
from montage_studio.dor_flow import DorFlow
from montage_studio.oneclick import instruction_for_mode, preset_path
from montage_studio.planner import (FPS, MAX_SHOT_FRAMES, Impact,
                                    PlanError, Sync, impacts, make_plan)
from montage_studio.production import (ensure_disk_space,
                                       estimate_production_bytes,
                                       produce, production_lock)
from montage_studio.production_render import assemble, render_checked

SYNC = Sync(0.0, 10.0, 960.0, 970.0)
VIDEO_FRAMES = 970 * FPS
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def kill_impacts(times):
    return [Impact(str(i + 1), t, round((t + 10.0) * FPS), "kill")
            for i, t in enumerate(times)]


def make_source(path, seconds=6):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"color=red:s=320x180:r=60:d={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:d={seconds}",
         "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", str(path)], check=True)


def shot_dict(frames=120):
    return {"shot_id": "shot-001", "source_start": 60,
            "source_end": 60 + frames, "output_start": 0,
            "output_end": frames, "anchor_event": "1",
            "anchor_output": 60,
            "events": [{"id": "1", "role": "kill", "match_time": 100.0,
                        "source_frame": 120, "output_frame": 60}],
            "camera": {}, "grade": 0.3}


class CandidateTests(unittest.TestCase):
    """Item 8: stale candidates are deleted and results verified."""

    def test_prepare_candidate_deletes_stale_and_rejects_dir(self):
        with tempfile.TemporaryDirectory() as td:
            stale = Path(td) / "candidate.mp4"
            stale.write_bytes(b"old")
            out = media.prepare_candidate(stale)
            self.assertFalse(out.exists())
            with self.assertRaises(media.MediaError):
                media.prepare_candidate(Path(td))
            with self.assertRaises(media.MediaError):
                media.prepare_candidate("")
            with self.assertRaises(media.MediaError):
                media.verify_candidate(stale)  # missing now
            stale.write_bytes(b"")
            with self.assertRaises(media.MediaError):
                media.verify_candidate(stale)  # empty

    @unittest.skipUnless(HAS_FFMPEG, "requires FFmpeg")
    def test_render_checked_and_assemble_ignore_stale_files(self):
        ffmpeg, ffprobe = media.tools()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source.mp4"
            music = root / "music.wav"
            make_source(source)
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "sine=frequency=220:d=6", "-c:a", "pcm_s16le",
                 str(music)], check=True)
            shot = shot_dict()
            # Stale try-candidate from an earlier attempt.
            (root / "segment-0000.mov.try0.mov").write_bytes(b"stale")
            row = render_checked(str(source), shot, root,
                                 "segment-0000.mov", ffmpeg, ffprobe,
                                 {"style": "clean", "grade": 0.0,
                                  "accent": 0.0}, draft=True)
            self.assertEqual(row["qa"]["frames"], 120)
            self.assertGreater((root / "segment-0000.mov").stat().st_size,
                               1000)
            plan = {"duration_frames": 120, "shots": [shot]}
            candidate, qa = assemble(root, ["segment-0000.mov"],
                                     str(music), plan, 0.0, ffmpeg,
                                     ffprobe, lambda s: None, draft=True)
            self.assertEqual(qa["status"], "DRAFT")
            first_size = candidate.stat().st_size
            # Poison the candidate + concat list, assemble again in
            # the same root: the fresh render must win.
            candidate.write_bytes(b"stale-junk")
            (root / "segments.ffconcat").write_text("junk")
            candidate2, qa2 = assemble(root, ["segment-0000.mov"],
                                       str(music), plan, 0.0, ffmpeg,
                                       ffprobe, lambda s: None,
                                       draft=True)
            self.assertEqual(qa2["status"], "DRAFT")
            self.assertGreater(candidate2.stat().st_size, 1000)
            self.assertNotEqual(candidate2.read_bytes()[:10],
                                b"stale-junk")
            self.assertGreater(first_size, 1000)

    @unittest.skipUnless(HAS_FFMPEG, "requires FFmpeg")
    def test_thumbnail_replaces_stale(self):
        ffmpeg, _ = media.tools()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source.mp4"
            make_source(source, seconds=4)
            dst = root / "thumb.png"
            dst.write_bytes(b"stale")
            out = preview.shot_thumbnail(str(source), shot_dict(), dst,
                                         ffmpeg)
            self.assertGreater(out.stat().st_size, 100)
            self.assertTrue(out.read_bytes().startswith(b"\x89PNG"))


class LockTests(unittest.TestCase):
    """Item 9: dead holder takeover, live/foreign holder stop."""

    def _patched(self, td):
        return patch("montage_studio.production.tempfile.gettempdir",
                     return_value=td)

    def test_lock_payload_and_nested_stop_names_path(self):
        with tempfile.TemporaryDirectory() as td, self._patched(td):
            marker = Path(td) / "AutoCine-Montage-Studio-production.lock"
            with production_lock():
                data = json.loads(marker.read_text())
                self.assertEqual(data["pid"], os.getpid())
                self.assertIn("started_at_wall", data)
                self.assertIn("process_start", data)
                with self.assertRaises(PlanError) as cm:
                    with production_lock():
                        pass
                self.assertIn(str(marker), str(cm.exception))
            self.assertFalse(marker.exists())

    def test_dead_holder_is_taken_over(self):
        with tempfile.TemporaryDirectory() as td, self._patched(td):
            marker = Path(td) / "AutoCine-Montage-Studio-production.lock"
            marker.write_text(json.dumps(
                {"pid": 999999, "token": "old",
                 "process_start": "proc:boot:1",
                 "started_at_wall": 0}))
            with production_lock():
                self.assertEqual(json.loads(marker.read_text())["pid"],
                                 os.getpid())
            self.assertFalse(marker.exists())

    def test_reused_pid_is_taken_over(self):
        with tempfile.TemporaryDirectory() as td, self._patched(td):
            marker = Path(td) / "AutoCine-Montage-Studio-production.lock"
            # Alive PID (ours) but a different process-start marker:
            # the recorded holder is gone, the PID was reused.
            marker.write_text(json.dumps(
                {"pid": os.getpid(), "token": "old",
                 "process_start": "proc:boot:1",
                 "started_at_wall": 0}))
            with production_lock():
                pass
            self.assertFalse(marker.exists())

    def test_foreign_marker_is_kept_and_path_named(self):
        with tempfile.TemporaryDirectory() as td, self._patched(td):
            marker = Path(td) / "AutoCine-Montage-Studio-production.lock"
            marker.write_text("foreign")
            with self.assertRaises(PlanError) as cm:
                with production_lock():
                    pass
            self.assertIn(str(marker), str(cm.exception))
            self.assertEqual(marker.read_text(), "foreign")


class DiskTests(unittest.TestCase):
    """Item 10: estimate + Japanese stop when short."""

    def test_estimate_scales_with_duration_aspects_capture(self):
        base = estimate_production_bytes(60 * FPS)
        self.assertGreater(estimate_production_bytes(120 * FPS), base)
        self.assertGreater(estimate_production_bytes(60 * FPS, aspects=2),
                           base)
        self.assertGreater(
            estimate_production_bytes(60 * FPS, capture=True), base)
        with self.assertRaises(PlanError):
            estimate_production_bytes(0)
        with self.assertRaises(PlanError):
            estimate_production_bytes(float("nan"))

    def test_ensure_disk_space_stops_in_japanese(self):
        usage = SimpleNamespace(free=1024)
        with tempfile.TemporaryDirectory() as td, patch.object(
                production.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(PlanError) as cm:
                ensure_disk_space(td, 500 * 1024 * 1024)
            self.assertIn("空き容量が足りない", str(cm.exception))
        with tempfile.TemporaryDirectory() as td:
            self.assertGreater(ensure_disk_space(td, 1), 0)


class EscapeTests(unittest.TestCase):
    """Item 11: filtergraph path escaping."""

    def test_escape_all_specials(self):
        self.assertEqual(
            media.escape_filter_path(r"C:\Windows\Fonts\meiryo.ttc"),
            r"C\:/Windows/Fonts/meiryo.ttc")
        self.assertEqual(
            media.escape_filter_path("/tmp/a:b'c,d;e[f]g=h.ttf"),
            r"/tmp/a\:b\'c\,d\;e\[f\]g\=h.ttf")
        self.assertEqual(media.escape_filter_path("/tmp/a\\b.ttf"),
                         r"/tmp/a\\b.ttf")
        for bad in ("", "   ", None, "/tmp/a\nb.ttf"):
            with self.assertRaises(media.MediaError):
                media.escape_filter_path(bad)

    @unittest.skipUnless(HAS_FFMPEG and Path(FONT).exists(),
                         "requires FFmpeg + DejaVu")
    def test_drawtext_with_special_font_name_renders(self):
        with tempfile.TemporaryDirectory() as td:
            weird = Path(td) / "a:b'c,d;e[f]g=h.ttf"
            shutil.copy(FONT, weird)
            vf = ("drawtext=fontfile='"
                  + media.escape_filter_path(weird)
                  + "':text='KILL':fontsize=40:fontcolor=white")
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
                 "-f", "lavfi", "-i", "color=black:s=320x180:d=0.1:r=10",
                 "-vf", vf, "-frames:v", "1", "-f", "null", "-"],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


class DorTraversalTests(unittest.TestCase):
    """Item 12: dor JSON filenames cannot escape the folder."""

    def test_validate_filename(self):
        self.assertEqual(validate_dor_filename("DOR clip1.mp4"),
                         "DOR clip1.mp4")
        for bad in ("../outside.mp4", "..\\outside.mp4", "sub/clip.mp4",
                    "/abs.mp4", "C:clip.mp4", "..", ".", "", "  ",
                    " clip.mp4"):
            with self.assertRaises(PlanError, msg=bad):
                validate_dor_filename(bad)

    def test_safe_folder_path_and_symlink_escape(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "match"
            folder.mkdir()
            (folder / "clip.mp4").write_bytes(b"x")
            self.assertEqual(safe_folder_path(folder, "clip.mp4"),
                             (folder / "clip.mp4").resolve())
            with self.assertRaises(PlanError):
                safe_folder_path(folder, "../clip.mp4")
            outside = Path(td) / "outside.mp4"
            outside.write_bytes(b"x")
            try:
                (folder / "link.mp4").symlink_to(outside)
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaises(PlanError):
                safe_folder_path(folder, "link.mp4")

    def test_build_clips_and_offsets_reject_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(PlanError):
                build_clips([("../evil.mp4", "Kill", 1.0, 2.0, [1])],
                            {}, td)
            self.assertEqual(
                parse_replay_offsets({"../evil.mp4": {"offsetSec": 1.0},
                                      "ok.mp4": {"offsetSec": 2.0}}),
                {"ok.mp4": 2.0})

    def test_load_folder_rejects_traversal_full_name(self):
        order = {f"P{i}#00{i}": f"Champ{i}" for i in range(5)}
        chaos = {f"Q{i}#10{i}": f"Enemy{i}" for i in range(5)}
        total = {"playerList": {"ORDER": order, "CHAOS": chaos},
                 "totalEvents": [
                     {"EventID": 0, "EventName": "GameStart",
                      "EventTime": 0.02},
                     {"EventID": 1, "EventName": "ChampionKill",
                      "EventTime": 100.0, "KillerName": "P0",
                      "VictimName": "Q0", "Assisters": []},
                     {"EventID": 2, "EventName": "GameEnd",
                      "EventTime": 400.0}]}
        clip = {"../outside.mp4": {"clipData": {"eventType": "Full",
                                                "clipEndTime": 405.0}},
                "basicGameData": {"summonerName": "P0#000",
                                  "champion": "Champ0",
                                  "gameDuration": 400.0}}
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            (folder / "TotalEvents.json").write_text(json.dumps(total))
            (folder / "ClipEvents.json").write_text(json.dumps(clip))
            with self.assertRaises(PlanError):
                DorFlow().load_folder(folder, lambda p: 415.0)


class FingerprintTests(unittest.TestCase):
    """Item 13: JSON content hash is part of the fingerprint."""

    def test_same_size_same_mtime_content_change_differs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            total = root / "TotalEvents.json"
            clip = root / "ClipEvents.json"
            export = root / "combined.json"
            total.write_text('{"a": 1111}')
            clip.write_text('{"b": 2222}')
            export.write_text('{"c": 3333}')
            dor = SimpleNamespace(
                recording_path=str(root / "rec.mp4"),
                total_events_path=str(total),
                clip_events_path=str(clip),
                selected=SimpleNamespace(riot_id="P0#000"),
                events=[{"event_id": 1, "time": 100.0}])
            replay = SimpleNamespace(
                rofl_path=str(root / "match.rofl"),
                selected=SimpleNamespace(riot_id="P0#000"),
                scan_result=SimpleNamespace(
                    length=400.0,
                    events=[{"event_id": 1, "time": 100.0}]))
            before = combined_fingerprint(dor, replay, str(export))
            stat = total.stat()
            total.write_text('{"a": 9999}')  # same size, new content
            os.utime(total, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            after = combined_fingerprint(dor, replay, str(export))
            self.assertNotEqual(before, after)
            # Unchanged inputs keep the same fingerprint.
            self.assertEqual(after,
                             combined_fingerprint(dor, replay, str(export)))


class PlannerCapTests(unittest.TestCase):
    """Item 14: Tier C music cap + giant-shot cap."""

    def test_tier_c_plan_never_exceeds_music(self):
        plan = make_plan(kill_impacts([100.0, 200.0, 300.0, 400.0]),
                         SYNC, VIDEO_FRAMES, [20.0, 24.0, 28.0], 4 * FPS)
        self.assertLessEqual(plan["duration_frames"], 4 * FPS)
        self.assertEqual(len(plan["shots"]), 1)
        self.assertEqual(plan["omitted_event_ids"], ["2", "3", "4"])
        self.assertTrue(any("BGMが終わります" in w
                            for w in plan["warnings"]))

    def test_no_beats_many_kills_truncated_to_music(self):
        plan = make_plan(kill_impacts([100.0 + 50 * i for i in range(10)]),
                         SYNC, VIDEO_FRAMES, [], 20 * FPS)
        self.assertLessEqual(plan["duration_frames"], 20 * FPS)
        for shot in plan["shots"]:
            self.assertLessEqual(
                shot["output_end"] - shot["output_start"], MAX_SHOT_FRAMES)

    def test_giant_chained_group_is_split_under_cap(self):
        # Kills every 2s chain into one group spanning 30s.
        plan = make_plan(kill_impacts([100.0 + 2 * i for i in range(16)]),
                         SYNC, VIDEO_FRAMES, [], 300 * FPS)
        self.assertGreater(len(plan["shots"]), 1)
        shown = [e["id"] for s in plan["shots"] for e in s["events"]]
        self.assertEqual(len(shown), 16)
        for shot in plan["shots"]:
            self.assertLessEqual(
                shot["output_end"] - shot["output_start"], MAX_SHOT_FRAMES)
            self.assertLessEqual(shot["output_end"], 300 * FPS)

    def test_music_too_short_for_first_kill_stops(self):
        with self.assertRaises(PlanError) as cm:
            make_plan(kill_impacts([100.0]), SYNC, VIDEO_FRAMES, [],
                      1 * FPS)
        self.assertIn("楽曲区間", str(cm.exception))


class BoundaryTests(unittest.TestCase):
    """Item 15: nan/inf/empty at major entrances."""

    def test_planner_boundaries(self):
        good = kill_impacts([100.0])
        for beats in ([float("nan")], [float("inf")], [-1.0], None, "x"):
            with self.assertRaises(PlanError, msg=repr(beats)):
                make_plan(good, SYNC, VIDEO_FRAMES, beats, 30 * FPS)
        with self.assertRaises(PlanError):
            make_plan(good, SYNC, True, [], 30 * FPS)
        with self.assertRaises(PlanError):
            make_plan(None, SYNC, VIDEO_FRAMES, [], 30 * FPS)
        with self.assertRaises(PlanError):
            make_plan(good, SYNC, VIDEO_FRAMES, [], 30 * FPS,
                      energy_at=lambda t: float("nan"))
        with self.assertRaises(PlanError):
            impacts([], [], SYNC, VIDEO_FRAMES)
        with self.assertRaises(PlanError):
            impacts([], "P0", SYNC, VIDEO_FRAMES)
        with self.assertRaises(PlanError):
            impacts(None, ["P0"], SYNC, VIDEO_FRAMES)

    def test_media_boundaries(self):
        for bad in ("", "  ", None):
            with self.assertRaises(media.MediaError):
                media.local_file(bad)
        with self.assertRaises(media.MediaError):
            media.decode_music("x.wav", "ffmpeg", 10, start=float("nan"))
        with self.assertRaises(media.MediaError):
            media.decode_pcm("x.wav", "ffmpeg", float("inf"))
        with self.assertRaises(media.MediaError):
            media.call([])
        with self.assertRaises(media.MediaError):
            media.duration({"format": {"duration": "nan"}})
        plan = {"schema": "AC_MONTAGE_PLAN_V1", "fps": FPS,
                "duration_frames": 120, "beat_frames": [60],
                "shots": [dict(shot_dict(), grade=float("nan"))]}
        with self.assertRaises(media.MediaError):
            media._validate_plan(plan, VIDEO_FRAMES, 30 * FPS)
        with self.assertRaises(media.MediaError):
            media.verify_output("x.mp4", float("nan"), "ffmpeg", "ffprobe")

    def test_production_and_project_boundaries(self):
        with self.assertRaises(PlanError):
            produce({}, "out.mp4")
        with self.assertRaises(PlanError):
            produce({"schema": "x"}, "")
        with self.assertRaises(PlanError):
            project.prepare({})
        with self.assertRaises(PlanError):
            project.prepare({"schema": "AC_MONTAGE_PROJECT_V1",
                             "music": "m.wav", "beats": []})
        with self.assertRaises(PlanError):
            project.output_mode_of(None)

    def test_dor_and_preview_and_oneclick_boundaries(self):
        with self.assertRaises(PlanError):
            DorFlow().load("", "a.json", "b.json", 100.0)
        with self.assertRaises(PlanError):
            DorFlow().load("rec.mp4", "a.json", "b.json", float("nan"))
        with self.assertRaises(PlanError):
            DorFlow().load_folder("", lambda p: 1.0)
        with self.assertRaises(PlanError):
            build_clips([("a.mp4", "Kill", float("nan"), 2.0, [1])],
                        {}, "/tmp")
        with tempfile.TemporaryDirectory() as td:
            draft = Path(td) / "draft.mp4"
            draft.write_bytes(b"x")
            with self.assertRaises(media.MediaError):
                preview.play_draft(draft, "ffplay", start=float("nan"))
            with self.assertRaises(media.MediaError):
                preview.play_draft(draft, "ffplay", start=float("inf"))
        with self.assertRaises(ValueError):
            preset_path("", "name")
        with self.assertRaises(ValueError):
            instruction_for_mode("auto", None)
        self.assertTrue(math.isfinite(estimate_production_bytes(FPS)))


if __name__ == "__main__":
    unittest.main()
