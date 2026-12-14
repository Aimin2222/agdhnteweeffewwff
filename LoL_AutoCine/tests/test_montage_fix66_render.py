"""fix66 render: smartcut partial stream-copy abolished, full
unified re-encode assemble, hard beat cuts by default (dissolve
only into finale/climax, <=0.15s), frame-exact boundaries,
GOP 15 + >=50Mbps-class rate control (NVENC 80M maxrate /
libx264 CRF16), pinned 60000 track timescale.

Synthetic data only; real FFmpeg only on tiny segments.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media
from montage_studio import production_render as render
from montage_studio.media import MediaError
from montage_studio.multiangle import composite_take
from montage_studio.production_render import (
    ASSEMBLE_GOP_FRAMES, CUTAWAY_CROSSFADE_SECONDS, ENCODE,
    ENCODE_NVENC, SMARTCUT_DISABLED_REASON, _assemble_encode_args,
    _plan_transitions)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def plan_with(rows_extra, durations=(0.25, 0.25, 0.25)):
    shots = []
    cursor = 0
    for i in range(len(durations)):
        shots.append({"shot_id": f"shot-{i:03d}",
                      "output_start": cursor,
                      "output_end": cursor + 240,
                      "anchor_output": cursor + 120,
                      "events": []})
        cursor += 240
    rows = []
    for i, extra in enumerate(rows_extra):
        row = {"presentation": {"transition": {
            "name": "dissolve", "duration": durations[i]}}}
        row.update(extra)
        rows.append(row)
    return {"shots": shots, "duration_frames": cursor,
            "auto_judgment": {"shots": rows}}


class TransitionSelectionTests(unittest.TestCase):
    def test_hard_cut_is_default(self):
        plan = plan_with([{}, {}, {}])
        self.assertEqual(_plan_transitions(plan),
                         [(None, 0.0), (None, 0.0)])

    def test_dissolve_only_into_finale_or_climax_capped(self):
        plan = plan_with([{}, {}, {"is_final": True}])
        trans = _plan_transitions(plan)
        self.assertEqual(trans[0], (None, 0.0))
        # 0.25s planned -> capped to 0.15s = exactly 9 frames.
        self.assertEqual(trans[1], ("dissolve", 9 / 60))
        plan = plan_with([{}, {"climax_aligned": True}, {}])
        trans = _plan_transitions(plan)
        self.assertEqual(trans[0], ("dissolve", 9 / 60))
        self.assertEqual(trans[1], (None, 0.0))

    def test_explicit_cut_and_fade_never_through_black(self):
        plan = plan_with([{}, {}, {"is_final": True}])
        plan["auto_judgment"]["shots"][1]["presentation"][
            "transition"] = {"name": "cut", "duration": 0.2}
        self.assertEqual(_plan_transitions(plan)[1], (None, 0.0))
        plan["auto_judgment"]["shots"][1]["presentation"][
            "transition"] = {"name": "fadeblack", "duration": 0.2}
        name, duration = _plan_transitions(plan)[1]
        self.assertEqual(name, "dissolve")
        self.assertLessEqual(duration, 0.15)
        # Whole frames only.
        self.assertAlmostEqual(duration * 60, round(duration * 60))

    def test_dissolve_never_covers_kill(self):
        plan = plan_with([{}, {"is_final": True}],
                         durations=(0.25, 0.25))
        plan["shots"][1]["anchor_output"] = 240 + 12  # 0.2s pre-roll
        # 0.2 - 0.10 = 0.10s -> 6 frames, still a dissolve.
        self.assertEqual(_plan_transitions(plan),
                         [("dissolve", 6 / 60)])
        plan["shots"][1]["anchor_output"] = 240 + 9
        self.assertEqual(_plan_transitions(plan), [(None, 0.0)])

    def test_cutaway_dissolve_shortened(self):
        self.assertEqual(CUTAWAY_CROSSFADE_SECONDS, 0.20)


class SmartcutAbolishedTests(unittest.TestCase):
    def test_stub_raises_with_reason(self):
        with self.assertRaises(MediaError) as ctx:
            render._assemble_smartcut(
                Path("."), [], "music", {}, 0.0, "ffmpeg",
                "ffprobe", lambda m: None, [], "16:9", "libx264")
        self.assertIn("smartcut", str(ctx.exception))
        self.assertIn("full unified re-encode",
                      str(ctx.exception))

    def test_assemble_never_calls_smartcut_and_records_reason(self):
        plan = plan_with([{}, {}, {"is_final": True}])
        candidate = Path("candidate.mp4")
        messages = []
        with patch.object(render, "_ffmpeg_has_filter",
                          return_value=True), \
                patch.object(
                    render, "_assemble_smartcut",
                    side_effect=AssertionError("smartcut called")), \
                patch.object(render, "_assemble_xfade",
                             return_value=(candidate, {})) as xfade, \
                patch.object(render.media, "correct_loudness",
                             return_value={}), \
                patch.object(render, "_quality_gate",
                             return_value={"passed": True}):
            _cand, qa = render.assemble(
                Path("."), ["a.mov", "b.mov", "c.mov"], "music.wav",
                plan, 0.0, "ffmpeg", "ffprobe", messages.append,
                segment_encoder="libx264")
        xfade.assert_called_once()
        self.assertEqual(qa["smartcut_disabled"],
                         SMARTCUT_DISABLED_REASON)
        self.assertEqual(qa["smartcut_skipped"],
                         SMARTCUT_DISABLED_REASON)
        self.assertTrue(any("smartcut" in m for m in messages))


class EncodeArgsTests(unittest.TestCase):
    def setUp(self):
        media._NVENC_PROBE_CACHE.clear()

    def tearDown(self):
        media._NVENC_PROBE_CACHE.clear()

    def test_segment_gop15(self):
        for args in (ENCODE, ENCODE_NVENC):
            self.assertEqual(args[args.index("-g") + 1], "15")
            self.assertEqual(
                args[args.index("-keyint_min") + 1], "15")
            self.assertEqual(
                args[args.index("-video_track_timescale") + 1],
                "60000")

    def test_cpu_assemble_args(self):
        encode, name, profile = _assemble_encode_args(
            "ffmpeg", segment_encoder="libx264")
        self.assertEqual(name, "libx264")
        self.assertIsNone(profile)
        self.assertNotIn("copy", encode)
        self.assertEqual(encode[encode.index("-crf") + 1], "16")
        self.assertEqual(encode[encode.index("-g") + 1],
                         str(ASSEMBLE_GOP_FRAMES))
        self.assertEqual(encode[encode.index("-bf") + 1], "0")
        self.assertEqual(
            encode[encode.index("-video_track_timescale") + 1],
            "60000")

    def test_nvenc_assemble_args_80m_gop15(self):
        media._NVENC_PROBE_CACHE["ffmpeg"] = {
            "ok": True, "reason": "",
            "profile": media.NVENC_PROFILES[0], "tried": 1}
        encode, name, profile = _assemble_encode_args(
            "ffmpeg", segment_encoder="h264_nvenc")
        self.assertEqual(name, "h264_nvenc")
        self.assertEqual(profile, "p5_hq_vbr_cq18")
        self.assertNotIn("copy", encode)
        self.assertEqual(encode[encode.index("-maxrate") + 1],
                         "80M")
        self.assertEqual(encode[encode.index("-bufsize") + 1],
                         "160M")
        self.assertEqual(encode[encode.index("-g") + 1], "15")
        self.assertEqual(
            encode[encode.index("-video_track_timescale") + 1],
            "60000")

    def test_known_cpu_bundle_never_uses_nvenc(self):
        media._NVENC_PROBE_CACHE["ffmpeg"] = {
            "ok": True, "reason": "",
            "profile": media.NVENC_PROFILES[0], "tried": 1}
        _encode, name, _profile = _assemble_encode_args(
            "ffmpeg", segment_encoder="libx264")
        self.assertEqual(name, "libx264")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe required")
class SyntheticAssembleTests(unittest.TestCase):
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

    def tearDown(self):
        self.tmp.cleanup()

    def segment(self, index, color, frames=60):
        name = f"segment-{index:04d}.mov"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-nostdin",
             "-y", "-f", "lavfi", "-i",
             f"color=c={color}:s=320x180:r=60",
             "-f", "lavfi", "-i",
             "sine=frequency=440:sample_rate=48000",
             "-frames:v", str(frames),
             "-c:v", "libx264", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", "-g", "60", "-bf", "0",
             "-video_track_timescale", "60000",
             "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
             "-shortest", str(self.root / name)],
            check=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        return name

    def frame_count(self, path):
        import json
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-count_frames", "-show_entries",
             "stream=nb_read_frames,time_base",
             "-of", "json", str(path)],
            check=True, capture_output=True, text=True).stdout
        stream = json.loads(out)["streams"][0]
        return (int(stream["nb_read_frames"]),
                stream["time_base"])

    def mean_rgb(self, path, frame):
        raw = subprocess.run(
            [FFMPEG, "-v", "error", "-i", str(path),
             "-vf", f"select='eq(n\\,{frame})',scale=1:1",
             "-vsync", "0", "-frames:v", "1",
             "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
            check=True, capture_output=True).stdout
        return tuple(raw[:3])

    def small_plan(self, rows_extra):
        shots = []
        cursor = 0
        for i in range(3):
            shots.append({"shot_id": f"shot-{i:03d}",
                          "output_start": cursor,
                          "output_end": cursor + 60,
                          "anchor_output": cursor + 40,
                          "events": []})
            cursor += 60
        rows = []
        for extra in rows_extra:
            row = {"presentation": {"transition": {
                "name": "dissolve", "duration": 0.25}}}
            row.update(extra)
            rows.append(row)
        return {"shots": shots, "duration_frames": cursor,
                "auto_judgment": {"shots": rows}}

    def test_hard_cut_then_finale_dissolve_exact_frames(self):
        names = [self.segment(0, "red"), self.segment(1, "green"),
                 self.segment(2, "blue")]
        plan = self.small_plan([{}, {}, {"is_final": True}])
        candidate, qa = render.assemble(
            self.root, names, self.music, plan, 0.0,
            FFMPEG, FFPROBE, lambda m: None, draft=True)
        self.assertEqual(qa["transitions"], [None, "dissolve"])
        self.assertEqual(qa["assemble_mode"], "full_reencode")
        self.assertEqual(qa["assemble_encoder"], "libx264")
        self.assertEqual(qa["assemble_gop_frames"], 15)
        self.assertEqual(qa["assemble_video_track_timescale"],
                         60000)
        self.assertEqual(qa["smartcut_disabled"],
                         SMARTCUT_DISABLED_REASON)
        self.assertEqual(self.frame_count(candidate),
                         (180, "1/60000"))
        # Hard cut at frame 60: 59 red, 60 green (no blend).
        r, g, _b = self.mean_rgb(candidate, 59)
        self.assertGreater(r, 150)
        self.assertLess(g, 80)
        r, g, _b = self.mean_rgb(candidate, 60)
        self.assertGreater(g, 100)
        self.assertLess(r, 80)
        # Finale dissolve 120..128: mid-blend has both colours.
        _r, g, b = self.mean_rgb(candidate, 124)
        self.assertGreater(g, 40)
        self.assertGreater(b, 40)
        _r, _g, b = self.mean_rgb(candidate, 140)
        self.assertGreater(b, 150)

    def test_concat_path_reencodes_and_pads_short_segment(self):
        # Second segment is 10 frames short of the plan; the
        # exact-frame graph must still deliver 120 frames.
        names = [self.segment(0, "red"),
                 self.segment(1, "blue", frames=50)]
        shots = [{"shot_id": "a", "output_start": 0,
                  "output_end": 60, "anchor_output": 40,
                  "events": []},
                 {"shot_id": "b", "output_start": 60,
                  "output_end": 120, "anchor_output": 100,
                  "events": []}]
        plan = {"shots": shots, "duration_frames": 120}
        candidate, qa = render.assemble(
            self.root, names, self.music, plan, 0.0,
            FFMPEG, FFPROBE, lambda m: None, draft=True)
        self.assertEqual(qa["assemble_encoder"], "libx264")
        self.assertNotEqual(qa["assemble_encoder"], "copy")
        self.assertEqual(qa["assemble_mode"], "full_reencode")
        self.assertEqual(self.frame_count(candidate)[0], 120)
        r, _g, _b = self.mean_rgb(candidate, 59)
        self.assertGreater(r, 150)
        _r, _g, b = self.mean_rgb(candidate, 60)
        self.assertGreater(b, 150)

    def test_composite_hard_cut_gop15_timescale(self):
        takes = []
        for i, color in enumerate(("red", "blue")):
            path = self.root / f"take{i}.mp4"
            subprocess.run(
                [FFMPEG, "-hide_banner", "-v", "error", "-nostdin",
                 "-y", "-f", "lavfi", "-i",
                 f"color=c={color}:s=320x180:r=60:d=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 str(path)],
                check=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            takes.append(path)
        windows = [{"angle": 0, "start": 0.0, "end": 1.0},
                   {"angle": 1, "start": 1.0, "end": 2.0}]
        out = self.root / "composite.mp4"
        result = composite_take(
            FFMPEG, takes, windows, out, width=320, height=180,
            encoder="cpu")
        self.assertEqual(result["frames"], 120)
        self.assertEqual(result["encode_mode"], "full_reencode")
        self.assertEqual(result["angle_transition"], "hard_cut")
        self.assertEqual(result["gop_frames"], 15)
        self.assertEqual(result["video_track_timescale"], 60000)
        self.assertEqual(self.frame_count(out),
                         (120, "1/60000"))
        # Boundary frame 60 is an I-frame and fully blue.
        flags = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "packet=flags", "-of", "csv=p=0",
             str(out)],
            check=True, capture_output=True, text=True
        ).stdout.splitlines()
        self.assertIn("K", flags[60])
        r, _g, _b = self.mean_rgb(out, 59)
        self.assertGreater(r, 150)
        _r, _g, b = self.mean_rgb(out, 60)
        self.assertGreater(b, 150)


class AudioWiringTests(unittest.TestCase):
    """fix66 audio wiring requested by the audio owner."""

    def auto_plan(self):
        plan = plan_with([{}, {}, {"is_final": True}])
        for i, row in enumerate(plan["auto_judgment"]["shots"]):
            row["presentation"]["energy"] = (0.0, 0.5, 1.0)[i]
            row["presentation"]["audio_events"] = [
                {"time": 2.0 + i * 4.0, "depth": 0.8,
                 "stop": False}]
        return plan

    def test_music_presentation_single_shallow_duck(self):
        expr, sfx = render._music_presentation(self.auto_plan())
        self.assertEqual(sfx, [])
        # No Gaussian duck, no sine landing dip, no lowpass.
        self.assertNotIn("exp(", expr)
        self.assertNotIn("sin(", expr)
        self.assertEqual(
            render._music_lowpass_dip_filter(self.auto_plan()), "")
        # Duck floor -3dB is in the expression.
        self.assertIn("max(0.7079", expr)
        envelope, ducks = render._music_envelope_ducks(
            self.auto_plan())
        self.assertEqual(len(ducks), 3)
        for _end, level in envelope:
            self.assertGreaterEqual(level, 0.32 * 0.89)
            self.assertLessEqual(level, 0.32 * 1.13)

    def test_mix_parts_use_media_audio_policy(self):
        parts = render._game_music_mix_parts(
            "xa1", 3, self.auto_plan(), "12.000000000")
        graph = ";".join(parts)
        self.assertIn("acompressor", graph)  # game_audio_filter
        self.assertIn(media.FINAL_LIMITER, graph)
        self.assertNotIn("lowpass", graph)
        self.assertNotIn("alimiter=limit=0.94", graph)

    def test_xfade_audio_boundary_is_concat_not_acrossfade(self):
        plan = self.auto_plan()
        calls = []

        def capture(args, **_kw):
            calls.append([str(a) for a in args])

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(media, "call", capture), \
                patch.object(media, "verify_candidate",
                             return_value=128), \
                patch.object(media, "verify_output",
                             return_value={}):
            render._assemble_xfade(
                Path(tmp),
                ["segment-0000.mov", "segment-0001.mov",
                 "segment-0002.mov"],
                "music.wav", plan, 0.0, "ffmpeg", "ffprobe",
                lambda m: None,
                [(None, 0.0), ("dissolve", 0.15)],
                segment_encoder="libx264")
        graph = calls[0][calls[0].index("-filter_complex") + 1]
        self.assertNotIn("acrossfade", graph)
        self.assertNotIn("apad=whole_dur", graph)
        self.assertIn("concat=n=2:v=0:a=1", graph)
        self.assertIn(media.FINAL_LIMITER, graph)
        self.assertNotIn("lowpass", graph)
        self.assertNotIn("copy", calls[0])


if __name__ == "__main__":
    unittest.main()
