"""fix36-B: smoother switches + music fade-out (synthetic only).

- recording <-> 3D cutaway crossfade shortened to 0.30s in
  fix44 (long dissolves double-expose two compositions and
  read as mosaic), shortened per range so a kept cutaway
  still reaches full 3D, no tmix ghosting, kill untouched
- scene xfade defaults short (fix44: hot 0.25 / medium 0.20 /
  quiet 0.15), floor/cap at assemble time, freeze-padded
  outgoing tail drifts instead of sitting frozen, total
  duration and kill/beat positions unchanged
- finale picture fade-out (72 frames) matched by a music +
  game-audio afade on BOTH the xfade and concat assemble paths
"""
import math
import os
from unittest.mock import patch
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from montage_studio import production_render
from montage_studio.planner import PlanError
from montage_studio.presentation import (
    TRANSITION_SECONDS, build_presentation, validate_presentation)
from montage_studio.production_render import (
    CUTAWAY_CROSSFADE_SECONDS, FINALE_FADE_FRAMES,
    MIN_CUTAWAY_FRAMES, STABILIZE_SMOOTHING,
    STABILIZE_TMIX_WEIGHTS, TRANSITION_MAX_SECONDS,
    TRANSITION_MIN_SECONDS, TRANSITION_TAIL_DRIFT,
    TRANSITION_TMIX_WEIGHTS, _audio_fade_filter,
    _cutaway_fade_seconds, _cutaway_graph,
    _finale_audio_fade_seconds, _plan_transitions,
    _stabilized_capture, _warp_video, assemble,
    cutaway_ranges, effect_filter)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
FPS = 60


def _shot(index, start, length=240, anchor_at=120, finale=False):
    return {"shot_id": f"shot-{index + 1:03d}",
            "output_start": start, "output_end": start + length,
            "anchor_output": start + anchor_at,
            "finale_tail": finale,
            "events": [{"output_frame": start + anchor_at,
                        "role": "kill"}]}


def _plan(shots, durations=None):
    plan = {"duration_frames": shots[-1]["output_end"],
            "shots": shots}
    if durations is not None:
        plan["auto_judgment"] = {"shots": [
            {"presentation": {
                "transition": {"name": "fade", "duration": d}}}
            for d in durations]}
    return plan


class CutawayCrossfadeTests(unittest.TestCase):
    def test_crossfade_lengthened_and_min_consistent(self):
        # fix44: 0.30s (was 0.70s; long dissolve = mosaic).
        self.assertEqual(CUTAWAY_CROSSFADE_SECONDS, 0.30)
        self.assertEqual(MIN_CUTAWAY_FRAMES, 18)
        # Half-width 0.15s ends well before a kill whose
        # protected window starts 1.2s ahead of it.
        self.assertLessEqual(CUTAWAY_CROSSFADE_SECONDS / 2,
                             1.2 - 0.85 + 1e-9)

    def test_fade_seconds_full_where_room(self):
        # Typical head cutaway (0,48) and long finale tail.
        self.assertEqual(_cutaway_fade_seconds(0, 48, 216), 0.30)
        self.assertEqual(_cutaway_fade_seconds(300, 600, 600), 0.30)
        self.assertEqual(_cutaway_fade_seconds(100, 300, 600), 0.30)

    def test_fade_seconds_shortened_for_short_ranges(self):
        # Edge range at the minimum: one fade; the full 0.30s
        # (fix44) still keeps the plateau.
        self.assertEqual(_cutaway_fade_seconds(0, 18, 216), 0.30)
        # Interior range at the minimum: two fades, 0.20s each.
        self.assertEqual(_cutaway_fade_seconds(100, 118, 600), 0.20)
        self.assertEqual(_cutaway_fade_seconds(100, 130, 600), 0.30)

    def test_every_kept_range_reaches_full_3d_plateau(self):
        for length in range(MIN_CUTAWAY_FRAMES, 240):
            edge = _cutaway_fade_seconds(0, length, 600)
            self.assertGreaterEqual(
                length / FPS - edge / 2, 0.1 - 1e-9, length)
            inner = _cutaway_fade_seconds(100, 100 + length, 600)
            self.assertGreaterEqual(
                length / FPS - inner, 0.1 - 1e-9, length)
            self.assertGreaterEqual(inner, 0.20)

    def test_short_tail_blink_still_dropped(self):
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        self.assertEqual(cutaway_ranges(shot), [(0, 48)])

    def test_graph_long_centred_fade_and_weak_tmix_window(self):
        graph = _cutaway_graph([(0, 48), (300, 600)], 600)
        # fix44: short 0.30s fades centred on the boundaries.
        # Fade-out centred on frame 48 (0.8s): starts 0.65s.
        self.assertIn("fade=t=out:st=0.650000:d=0.300:alpha=1", graph)
        # Fade-in centred on frame 300 (5.0s): starts 4.85s.
        self.assertIn("fade=t=in:st=4.850000:d=0.300:alpha=1", graph)
        # tmix ghosting abolished (fix44): plain alpha overlay.
        self.assertNotIn("tmix", graph)
        self.assertIn("overlay", graph)
        self.assertIn("lt(t,0.950000)", graph)
        self.assertIn("gte(t,4.850000)", graph)
        self.assertTrue(graph.endswith("[v];"))


class SceneTransitionTests(unittest.TestCase):
    def test_presentation_defaults_lengthened(self):
        # fix44: short cut-centred fades (was hot 0.65 / medium
        # 0.58 / quiet 0.50; long dissolves read as mosaic).
        self.assertEqual(TRANSITION_SECONDS,
                         {"hot": 0.25, "medium": 0.20, "quiet": 0.15})
        shot = _shot(0, 0)
        for tier, expected in TRANSITION_SECONDS.items():
            pres = build_presentation(
                shot, {"tier": tier, "energy": 0.5, "index": 0})
            self.assertEqual(pres["transition"]["duration"], expected)
            validate_presentation(pres)

    def test_validation_bounds(self):
        base = {"tier": "hot", "energy": 0.5, "factor": 1.0}
        # Old plans stay valid up to the 0.80 validator cap,
        # even though auto defaults are now <= 0.25 (fix44).
        for ok in (0.15, 0.18, 0.25, 0.45, 0.65, 0.70, 0.80):
            out = validate_presentation(dict(
                base, transition={"name": "fade", "duration": ok}))
            self.assertEqual(out["transition"]["duration"], ok)
        with self.assertRaises(PlanError):
            validate_presentation(dict(
                base, transition={"name": "fade", "duration": 0.81}))

    def test_plan_transitions_floor_and_cap(self):
        shots = [_shot(0, 0), _shot(1, 240), _shot(2, 480)]
        # fix44 assemble floor/cap: 0.12s / 0.30s.  A too-short
        # 0.05s is floored; an old-plan 0.70s is capped.
        self.assertEqual(
            (TRANSITION_MIN_SECONDS, TRANSITION_MAX_SECONDS),
            (0.12, 0.30))
        plan = _plan(shots, [0.05, 0.70, 0.55])
        # fix61: xfade "fade" goes through black, so every
        # planned transition renders as a true dissolve.
        self.assertEqual(
            _plan_transitions(plan),
            [("dissolve", TRANSITION_MIN_SECONDS),
             ("dissolve", TRANSITION_MAX_SECONDS)])

    def test_plan_transitions_never_cover_kill(self):
        for anchor_at in (6, 18, 30, 60, 120):
            shots = [_shot(0, 0),
                     _shot(1, 240, anchor_at=anchor_at)]
            plan = _plan(shots, [0.55, 0.55])
            (name, duration), = _plan_transitions(plan)
            if anchor_at / FPS - 0.10 < 0.05:
                self.assertIsNone(name)
            else:
                self.assertLessEqual(
                    duration, anchor_at / FPS - 0.10 + 1e-9)
                self.assertGreater(duration, 0)

    def test_edge_dips_lengthened_finale_fog_fade(self):
        # glint puts effects in play (grain was abolished in
        # fix42 and no longer triggers the edge dips).
        style = {"style": "clean", "grade": 0., "accent": 0.,
                 "effects": {"glint": 0.25}}
        dip = effect_filter(style, _shot(1, 0, length=216))
        # fix38/fix43: partial fog dips (brightness -0.16 max
        # over 0.3s at both edges), never fade to black.
        self.assertIn("-0.16*max(0,1-t/0.3)", dip)
        self.assertIn("-0.16*max(0,(t-3.3000)/0.3)", dip)
        self.assertNotIn("fade=t=in:s=0:n=18", dip)
        finale = effect_filter(
            {"style": "clean", "grade": 0., "accent": 0.},
            _shot(3, 0, length=420, finale=True))
        # Finale fog fade: brightness eases to -0.12 (fix56
        # cap; fix45 -0.16 double-darkened corners with the
        # haze) over the FINALE_FADE_FRAMES window after the
        # afterglow, never true black.
        start = (420 - FINALE_FADE_FRAMES) / 60
        self.assertIn(f"-0.12*clip((t-{start:.4f})/"
                      f"{FINALE_FADE_FRAMES / 60:.4f},0,1)", finale)
        self.assertNotIn("fade=t=out", finale)


class FinaleAudioFadeTests(unittest.TestCase):
    def test_fade_matches_finale_picture_fade(self):
        plan = _plan([_shot(0, 0, length=420, finale=True)])
        self.assertEqual(_finale_audio_fade_seconds(plan),
                         FINALE_FADE_FRAMES / FPS)
        # Short finale with room after the kill: picture fade
        # is n//2 frames (afterglow already satisfied), audio
        # mirrors it.
        plan = _plan([_shot(0, 0, length=100, anchor_at=20,
                            finale=True)])
        self.assertAlmostEqual(_finale_audio_fade_seconds(plan),
                               50 / FPS, places=3)
        # Kill near the end: fix56 afterglow (0.4s) pushes the
        # fade start out, leaving only the minimal fade --
        # the final kill is never crushed by the fade.
        plan = _plan([_shot(0, 0, length=120, anchor_at=60,
                            finale=True)])
        self.assertAlmostEqual(_finale_audio_fade_seconds(plan),
                               36 / FPS, places=3)

    def test_no_finale_tail_still_eases_out(self):
        plan = _plan([_shot(0, 0), _shot(1, 240)])
        self.assertEqual(_finale_audio_fade_seconds(plan), 1.2)
        frag = _audio_fade_filter(plan)
        self.assertIn("afade=t=out:st=6.800:d=1.200:curve=hsin", frag)

    def test_short_plan_fade_clamped(self):
        plan = _plan([_shot(0, 0, length=60, finale=True)])
        self.assertEqual(_finale_audio_fade_seconds(plan), 0.5)
        plan = _plan([_shot(0, 0, length=4)])
        self.assertEqual(_finale_audio_fade_seconds(plan), 0.0)
        self.assertEqual(_audio_fade_filter(plan), "")


def _rms(path, start, seconds):
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-ss", str(start), "-t", str(seconds),
         "-i", str(path), "-map", "0:a", "-ac", "1", "-ar", "48000",
         "-f", "s16le", "-"], capture_output=True, check=True).stdout
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg required")
class SyntheticAssembleTests(unittest.TestCase):
    def _segments(self, root, colours):
        names = []
        for i, colour in enumerate(colours):
            name = f"segment-{i:04d}.mov"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 f"color=c={colour}:s=320x180:r=60:d=2",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                 "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", str(root / name)], check=True)
            names.append(name)
        music = root / "music.wav"
        subprocess.run(
            [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
             "sine=frequency=220:duration=12", str(music)], check=True)
        return names, music

    def test_xfade_path_duration_and_music_fade(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names, music = self._segments(
                root, ("red", "green", "blue"))
            shots = [_shot(0, 0, length=120, anchor_at=60),
                     _shot(1, 120, length=120, anchor_at=60),
                     _shot(2, 240, length=120, anchor_at=60,
                           finale=True)]
            # Short durations inside the fix44 floor/cap.
            plan = _plan(shots, [0.18, 0.24, 0.30])
            candidate, qa = assemble(
                root, names, music, plan, 0.0, FFMPEG, FFPROBE,
                lambda m: None, draft=True)
            self.assertNotIn("transition_fallback", qa)
            # fix61: dissolve, never fade-through-black.
            self.assertEqual(qa["transitions"],
                             ["dissolve", "dissolve"])
            # fix56 afterglow: fade is 36 frames (0.6s), not 1.0s
            self.assertEqual(qa["audio_fade_out_seconds"], 0.6)
            # Total duration preserved (3 x 2s) despite xfades.
            self.assertAlmostEqual(qa["video_seconds"], 6.0, delta=0.15)
            before = _rms(candidate, 3.6, 0.8)   # before fade (5.0s)
            tail = _rms(candidate, 5.8, 0.2)     # inside fade tail
            self.assertGreater(before, 1000)
            self.assertLess(tail, before * 0.25)

    def test_concat_path_music_fade(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names, music = self._segments(root, ("red", "blue"))
            shots = [_shot(0, 0, length=120, anchor_at=60),
                     _shot(1, 120, length=120, anchor_at=60,
                           finale=True)]
            plan = _plan(shots)  # manual: concat-copy join
            candidate, qa = assemble(
                root, names, music, plan, 0.0, FFMPEG, FFPROBE,
                lambda m: None, draft=True)
            self.assertEqual(qa["assemble_encoder"], "copy")
            self.assertEqual(qa["audio_fade_out_seconds"], 0.6)  # fix56 afterglow
            self.assertAlmostEqual(qa["video_seconds"], 4.0, delta=0.15)
            before = _rms(candidate, 1.8, 0.8)   # fade starts 3.0s
            tail = _rms(candidate, 3.8, 0.2)
            self.assertGreater(before, 1000)
            self.assertLess(tail, before * 0.25)

    def test_cutaway_graph_renders_smooth_blend(self):
        # Recording red, filmed 3D blue; ranges at both ends.
        graph = _cutaway_graph([(0, 48), (180, 240)], 240)
        fc = ("[0:v]format=yuv420p[game];[1:v]format=yuv420p[cam];"
              + graph.rstrip(";"))
        raw = subprocess.run(
            [FFMPEG, "-v", "error",
             "-f", "lavfi", "-i", "color=c=red:s=64x64:r=60:d=4",
             "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=60:d=4",
             "-filter_complex", fc, "-map", "[v]",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True).stdout
        frame = 64 * 64 * 3
        self.assertEqual(len(raw) // frame, 240)

        def mean_rgb(at_frame):
            px = raw[at_frame * frame:(at_frame + 1) * frame]
            return tuple(sum(px[c::3]) / (64 * 64) for c in range(3))

        r, _g, b = mean_rgb(12)          # full 3D plateau: blue
        self.assertGreater(b, 150)
        self.assertLess(r, 80)
        r, _g, b = mean_rgb(48)          # boundary centre: blend
        self.assertGreater(r, 60)
        self.assertGreater(b, 60)
        r, _g, b = mean_rgb(120)         # protected recording: red
        self.assertGreater(r, 150)
        self.assertLess(b, 80)
        r, _g, b = mean_rgb(228)         # finale tail: blue again
        self.assertGreater(b, 150)

    def test_tail_drift_constant_is_subtle(self):
        self.assertGreater(TRANSITION_TAIL_DRIFT, 0)
        self.assertLessEqual(TRANSITION_TAIL_DRIFT, 0.04)
        self.assertEqual(
            production_render.TRANSITION_TMIX_WEIGHTS, "1 7")

    def test_stabilize_strengthened(self):
        # fix36-B: longer lowpass window + motion-blur shutter
        # on the filmed take only.
        self.assertEqual(STABILIZE_SMOOTHING, 40)
        self.assertEqual(STABILIZE_TMIX_WEIGHTS, "1 2 1")

    def test_warp_uses_blend_interpolation(self):
        points = [[0, 0], [60, 30], [120, 120]]
        graph = _warp_video("raw", points, "v")
        self.assertIn("minterpolate=fps=60:mi_mode=blend", graph)
        self.assertNotIn(",fps=60,", graph)
        fallback = _warp_video("raw", points, "v",
                               interpolate=False)
        self.assertIn(",fps=60,", fallback)

    def test_warp_blend_exact_frame_count(self):
        points = [[0, 0], [60, 30], [120, 120]]
        graph = ("[0:v]format=yuv420p[raw];"
                 + _warp_video("raw", points, "v").rstrip(";"))
        raw = subprocess.run(
            [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=s=320x180:r=60:d=2",
             "-filter_complex", graph, "-map", "[v]",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True, check=True).stdout
        self.assertEqual(len(raw) // (320 * 180), 120)

    def test_stabilized_capture_runs_with_new_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            take = root / "take.mp4"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 "testsrc2=s=320x180:r=60:d=1",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 str(take)], check=True)
            with patch.dict(os.environ,
                            {"MONTAGE_STABILIZE": "1"}):
                out, method = _stabilized_capture(
                    take, FFMPEG, root / "segment.mov")
            if out is None:
                self.skipTest(f"no stabilize filter here: {method}")
            self.assertIn(method, ("vidstab", "deshake"))
            self.assertTrue(Path(out).is_file())


if __name__ == "__main__":
    unittest.main()
