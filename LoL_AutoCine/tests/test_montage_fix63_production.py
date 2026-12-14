"""fix63 production: replay-only take merging (normal take
shared, 14 -> 10), smart-cut assemble (copy except dissolve
heads, strict eligibility, xfade fallback).  Synthetic data;
real FFmpeg only on tiny segments."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import live_capture, production
from montage_studio import production_render as render
from montage_studio.live_capture import (
    capture_shots_with_multiangle)
from montage_studio.media import MediaError
from montage_studio.production import _file_info, _replayonly_captures

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def record(root, sid, suffix=""):
    video = f"{sid}{suffix}-capture.mp4"
    audio = f"{sid}{suffix}-capture.wav"
    (root / video).write_bytes(b"video-" + video.encode())
    (root / audio).write_bytes(b"audio-" + audio.encode())
    return {"video": video, "audio": audio,
            "qa": {"camera_style": "lolnam_cinema"},
            "video_info": _file_info(root / video),
            "audio_info": _file_info(root / audio)}


class ReplayonlyMergingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "root"
        self.root.mkdir()
        self.replay_root = Path(self.tmp.name) / "replay"
        self.plan = {"shots": [{"shot_id": "shot-001"},
                               {"shot_id": "shot-002"}]}
        self.messages = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_shared_normal_take_accepted(self):
        captures = {"shot-001": record(self.root, "shot-001")}
        extra = {"takes": {"shot-001": dict(captures["shot-001"])},
                 "failures": [{"shot_id": "shot-002",
                               "reason": "撮影失敗"}]}
        raw, diag = _replayonly_captures(
            self.root, self.replay_root, self.plan, captures,
            extra, self.messages.append)
        self.assertEqual(
            diag["shots"]["shot-001"]["source"],
            "normal_take_shared")
        self.assertEqual(diag["shared_normal_take_shots"],
                         ["shot-001"])
        self.assertEqual(diag["dedicated_take_shots"], [])
        self.assertEqual(diag["recording_fallback_shots"],
                         ["shot-002"])
        self.assertTrue(
            (self.replay_root / "shot-001-capture.mp4").is_file())
        self.assertEqual(
            raw["shot-001"]["qa"]["replayonly"]["source"],
            "normal_take_shared")

    def test_no_dedicated_take_shares_normal(self):
        captures = {"shot-001": record(self.root, "shot-001"),
                    "shot-002": record(self.root, "shot-002")}
        raw, diag = _replayonly_captures(
            self.root, self.replay_root, self.plan, captures,
            {"takes": {}, "failures": []}, self.messages.append)
        self.assertEqual(diag["status"], "ready")
        self.assertEqual(len(raw), 2)
        self.assertEqual(
            sorted(diag["shared_normal_take_shots"]),
            ["shot-001", "shot-002"])

    def test_real_dedicated_take_still_wins(self):
        captures = {"shot-001": record(self.root, "shot-001")}
        dedicated = record(self.root, "shot-001", "-replayonly")
        extra = {"takes": {"shot-001": dedicated},
                 "failures": []}
        _raw, diag = _replayonly_captures(
            self.root, self.replay_root, self.plan, captures,
            extra, self.messages.append)
        self.assertEqual(diag["shots"]["shot-001"]["source"],
                         "replayonly_take")
        self.assertEqual(diag["dedicated_take_shots"],
                         ["shot-001"])
        copied = (self.replay_root
                  / "shot-001-capture.mp4").read_bytes()
        self.assertIn(b"-replayonly", copied)

    def test_no_filmed_shots_makes_no_version(self):
        raw, diag = _replayonly_captures(
            self.root, self.replay_root, self.plan, {},
            {"takes": {}, "failures": []}, self.messages.append)
        self.assertIsNone(raw)
        self.assertEqual(diag["status"], "no_filmed_shots")


class CaptureSharingTests(unittest.TestCase):
    OPTIONS = {"scope": "all", "confirmed_same_replay": True,
               "confirmed_exclusive": True,
               "approved": {"BLUE": ["lolnam_cinema"]}}

    def test_normal_record_handed_over_as_replayonly(self):
        normal = {"shot-001": {"video": "a.mp4",
                               "audio": "a.wav", "qa": {}}}
        dedicated = {"shot-002-replayonly": {
            "video": "b.mp4", "audio": "b.wav", "qa": {}}}

        def fake_impl(*args, **kwargs):
            info = kwargs["session_info"]
            info["replayonly_shots"] = {
                "shot-001": {"source": "normal_take_shared",
                             "style": "lolnam_cinema"},
                "shot-002": {"source": "replayonly_take",
                             "style": "lolnam_cinema"}}
            info["replayonly_meta"] = {
                "shot-002-replayonly": {"shot_id": "shot-002"}}
            info["angle_meta"] = {}
            info["shots"] = {}
            return {**normal, **dedicated}

        with patch.object(live_capture, "_capture_shots_impl",
                          fake_impl):
            result = capture_shots_with_multiangle(
                {}, {"shots": []}, dict(self.OPTIONS),
                Path("."), "ffmpeg", "ffprobe",
                multiangle=False, replayonly=True)
        takes = result["replayonly"]["takes"]
        self.assertEqual(sorted(takes), ["shot-001", "shot-002"])
        self.assertEqual(takes["shot-001"]["video"], "a.mp4")
        self.assertEqual(takes["shot-002"]["video"], "b.mp4")
        # Shared record is a copy, not the normal dict itself.
        self.assertIsNot(takes["shot-001"],
                         result["normal"]["shot-001"])


def make_segment(path, frames=180, size=(1920, 1080), gop=60,
                 color="0x406080"):
    subprocess.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-nostdin", "-y",
         "-f", "lavfi", "-i",
         f"color=c={color}:s={size[0]}x{size[1]}:r=60",
         "-f", "lavfi", "-i",
         "sine=frequency=440:sample_rate=48000",
         "-frames:v", str(frames),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
         "-pix_fmt", "yuv420p", "-g", str(gop),
         "-keyint_min", str(gop), "-sc_threshold", "0",
         "-bf", "0",
         # Real segment renders use ENCODE's 60000 timescale;
         # smart-cut pieces must share it to concat-copy.
         "-video_track_timescale", "60000",
         "-c:a", "aac", "-ar", "48000", "-ac", "2",
         "-shortest", str(path)],
        check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)


def smartcut_plan(lengths=(180, 180)):
    shots = []
    cursor = 0
    for length in lengths:
        shots.append({"output_start": cursor,
                      "output_end": cursor + length,
                      "anchor_output": cursor + 90,
                      "events": []})
        cursor += length
    return {"shots": shots, "duration_frames": cursor}


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe required")
class SmartcutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.music = self.root / "music.wav"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-nostdin",
             "-y", "-f", "lavfi", "-i",
             "sine=frequency=220:sample_rate=48000:duration=8",
             "-c:a", "pcm_s16le", str(self.music)],
            check=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.messages = []

    def tearDown(self):
        self.tmp.cleanup()

    def segments(self, **kw):
        names = []
        for i, color in enumerate(("0x406080", "0x804060")):
            name = f"segment-{i}.mov"  # real segment renders are .mov
            make_segment(self.root / name, color=color, **kw)
            names.append(name)
        return names

    def test_smartcut_copies_except_dissolve_head(self):
        names = self.segments()
        plan = smartcut_plan()
        candidate, qa = render._assemble_smartcut(
            self.root, names, self.music, plan, 0.0,
            FFMPEG, FFPROBE, self.messages.append,
            [("dissolve", 0.2)], render.ASPECT_HORIZONTAL,
            "libx264")
        self.assertTrue(Path(candidate).is_file())
        self.assertEqual(qa["assemble_encoder"], "smartcut_copy")
        self.assertEqual(qa["video_encoder"], "libx264")
        smart = qa["smartcut"]
        self.assertEqual(smart["reencoded_frames"], 60)
        self.assertEqual(smart["copied_frames"], 300)
        self.assertGreater(smart["copied_frames"],
                           smart["reencoded_frames"])
        # Pieces are intermediates and cleaned up.
        piece_dir = self.root / "smartcut-pieces"
        self.assertEqual(list(piece_dir.glob("piece-*")), [])

    def test_smartcut_rejects_unknown_encoder_and_env_off(self):
        names = self.segments()
        with self.assertRaises(MediaError):
            render._assemble_smartcut(
                self.root, names, self.music, smartcut_plan(),
                0.0, FFMPEG, FFPROBE, self.messages.append,
                [("dissolve", 0.2)], render.ASPECT_HORIZONTAL,
                "unknown_encoder")
        with patch.dict(os.environ, {"MONTAGE_SMARTCUT": "0"}):
            with self.assertRaises(MediaError):
                render._assemble_smartcut(
                    self.root, names, self.music,
                    smartcut_plan(), 0.0, FFMPEG, FFPROBE,
                    self.messages.append, [("dissolve", 0.2)],
                    render.ASPECT_HORIZONTAL, "libx264")

    def test_smartcut_requires_keyframe_at_copy_start(self):
        names = self.segments(gop=1000)
        with self.assertRaises(MediaError):
            render._assemble_smartcut(
                self.root, names, self.music, smartcut_plan(),
                0.0, FFMPEG, FFPROBE, self.messages.append,
                [("dissolve", 0.2)], render.ASPECT_HORIZONTAL,
                "libx264")

    def test_smartcut_requires_uniform_segments(self):
        names = self.segments()
        make_segment(self.root / names[1], size=(256, 144))
        with self.assertRaises(MediaError):
            render._assemble_smartcut(
                self.root, names, self.music, smartcut_plan(),
                0.0, FFMPEG, FFPROBE, self.messages.append,
                [("dissolve", 0.2)], render.ASPECT_HORIZONTAL,
                "libx264")

    def test_assemble_falls_back_to_xfade_and_records_why(self):
        plan = smartcut_plan()
        plan["auto_judgment"] = {"shots": [
            {"presentation": {"transition": {
                "name": "dissolve", "duration": 0.2}}},
            {"presentation": {}}]}
        candidate = self.root / "candidate.mp4"
        candidate.write_bytes(b"x")
        with patch.object(render, "_ffmpeg_has_filter",
                          return_value=True), \
                patch.object(render, "_assemble_smartcut",
                             side_effect=MediaError("no keyframe")), \
                patch.object(render, "_assemble_xfade",
                             return_value=(candidate, {})) as xfade, \
                patch.object(render.media, "correct_loudness",
                             return_value={}), \
                patch.object(render, "_quality_gate",
                             return_value={"passed": True}):
            _cand, qa = render.assemble(
                self.root, ["a.mp4", "b.mp4"], self.music, plan,
                0.0, FFMPEG, FFPROBE, self.messages.append,
                segment_encoder="libx264")
        xfade.assert_called_once()
        self.assertEqual(qa["smartcut_skipped"], "no keyframe")

    def test_assemble_draft_never_tries_smartcut(self):
        plan = smartcut_plan()
        plan["auto_judgment"] = {"shots": [
            {"presentation": {"transition": {
                "name": "dissolve", "duration": 0.2}}},
            {"presentation": {}}]}
        candidate = self.root / "candidate.mp4"
        candidate.write_bytes(b"x")
        with patch.object(render, "_ffmpeg_has_filter",
                          return_value=True), \
                patch.object(render, "_assemble_smartcut") as smart, \
                patch.object(render, "_assemble_xfade",
                             return_value=(candidate, {})), \
                patch.object(render, "_quality_gate",
                             return_value={"passed": True}):
            render.assemble(
                self.root, ["a.mp4", "b.mp4"], self.music, plan,
                0.0, FFMPEG, FFPROBE, self.messages.append,
                draft=True, segment_encoder="libx264")
        smart.assert_not_called()


if __name__ == "__main__":
    unittest.main()
