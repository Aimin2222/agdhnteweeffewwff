"""fix66 audio: stable BGM, game audio -6..-12dB, limiter,
ducking floored at -3dB, no silence gap at shot boundaries,
-14 LUFS normalization (review 2357 Gemini/Qwen).

Root causes pinned here:
- per-shot music envelope stepped up to 6.7dB in one frame and
  each kill stacked two dips reaching ~-9.9dB for 0.12-0.15s;
- the xfade/smart-cut assemble acrossfaded SILENCE padding
  against the incoming segment, so game audio faded in from
  zero over the whole 0.12-0.30s transition at every boundary
  (measured -14dB in the first 50ms after a 0.15s boundary);
- game audio sat only -2.1dB under the music at kills with a
  one-frame +6.4dB gate step, masking the BGM;
- alimiter auto level (the default) re-gained the whole mix.
"""
import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from montage_studio import media
from montage_studio.music import (
    MUSIC_BASE_VOLUME, MUSIC_DUCK_MIN_FACTOR, clamp_duck_depth,
    music_gain_expr, stable_music_level)
from montage_studio.planner import PlanError

FFMPEG = shutil.which("ffmpeg")


def _db(ratio):
    return 20 * math.log10(ratio)


def _run_graph(graph, inputs):
    """Lavfi inputs -> mono f32 samples at 48kHz via a filter graph."""
    cmd = [FFMPEG, "-v", "error", "-nostdin"]
    for source in inputs:
        cmd += ["-f", "lavfi", "-i", source]
    cmd += ["-filter_complex", graph, "-map", "[a]",
            "-f", "f32le", "-ac", "1", "-ar", "48000", "-"]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype="<f4").astype(float)


def _rms_db(samples, start, end):
    window = samples[int(start * 48000):int(end * 48000)]
    return _db(float(np.sqrt(np.mean(window * window))))


class LevelPolicyTests(unittest.TestCase):
    def test_game_audio_inside_minus6_to_minus12_db(self):
        for level in (media.GAME_AUDIO_BASE_VOLUME,
                      media.GAME_AUDIO_KILL_VOLUME):
            rel = _db(level / MUSIC_BASE_VOLUME)
            self.assertGreaterEqual(rel, -12.0)
            self.assertLessEqual(rel, -6.0)

    def test_stable_music_level_within_one_db(self):
        levels = [stable_music_level(e / 10) for e in range(11)]
        self.assertLessEqual(
            _db(max(levels) / min(levels)), 2.0 + 1e-9)
        for level in levels:
            self.assertLessEqual(
                abs(_db(level / MUSIC_BASE_VOLUME)), 1.0 + 1e-9)
        # Out-of-range energy clamps instead of widening the swing.
        self.assertEqual(stable_music_level(-5), levels[0])
        self.assertEqual(stable_music_level(5), levels[-1])

    def test_duck_depth_clamped_to_minus3_db(self):
        self.assertAlmostEqual(
            1.0 - clamp_duck_depth(0.97), MUSIC_DUCK_MIN_FACTOR)
        self.assertAlmostEqual(
            _db(MUSIC_DUCK_MIN_FACTOR), -3.0, places=6)
        self.assertEqual(clamp_duck_depth(-1), 0.0)
        self.assertEqual(clamp_duck_depth(0.12), 0.12)

    def test_gain_expr_rejects_bad_input(self):
        with self.assertRaises(PlanError):
            music_gain_expr(envelope=[(2.0, float("nan"))])
        with self.assertRaises(PlanError):
            music_gain_expr(envelope=[(2.0, 0.3), (1.0, 0.3)])
        with self.assertRaises(PlanError):
            music_gain_expr(duck_events=[{"time": -1, "depth": 0.2}])
        with self.assertRaises(PlanError):
            stable_music_level(float("inf"))


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class MusicGainExprTests(unittest.TestCase):
    def _tone(self, expr, seconds=6):
        return _run_graph(
            f"[0:a]volume='{expr}':eval=frame[a]",
            [f"sine=frequency=440:sample_rate=48000:duration={seconds}"])

    def test_constant_when_no_envelope_or_duck(self):
        self.assertEqual(music_gain_expr(), "0.3200")
        samples = self._tone(music_gain_expr(), seconds=3)
        self.assertAlmostEqual(
            _rms_db(samples, 0.2, 1.2), _rms_db(samples, 1.8, 2.8),
            delta=0.1)

    def test_old_wide_envelope_clamped_and_glides(self):
        # The old envelope extremes: 0.32*0.58 and 0.32*1.26.
        expr = music_gain_expr(envelope=[(2.0, 0.1856), (4.0, 0.4032)])
        self.assertNotIn("if(lt", expr)  # no one-frame step
        samples = self._tone(expr)
        quiet = _rms_db(samples, 0.4, 1.4)
        loud = _rms_db(samples, 2.6, 3.6)
        # Clamped to +-1dB: at most ~2dB apart, not 6.7dB.
        self.assertLessEqual(loud - quiet, 2.1)
        self.assertGreater(loud - quiet, 1.0)  # shading survives
        # Mid-glide level sits between the two plateaus.
        mid = _rms_db(samples, 1.9, 2.1)
        self.assertGreater(mid, quiet)
        self.assertLess(mid, loud)

    def test_stacked_ducks_never_below_minus3_db(self):
        # Two overlapping maximal dips (the old code reached
        # ~-9.9dB here); the floor must hold at -3dB.
        expr = music_gain_expr(duck_events=[
            {"time": 3.0, "depth": 0.97},
            {"time": 3.05, "depth": 0.97}])
        self.assertIn("max(0.7079,", expr)
        samples = self._tone(expr)
        baseline = _rms_db(samples, 0.4, 1.4)
        dipped = _rms_db(samples, 2.92, 3.02)
        self.assertGreaterEqual(dipped - baseline, -3.4)
        self.assertLess(dipped - baseline, -1.0)  # dip is audible
        # Fully recovered shortly after the kill: no long hole.
        self.assertAlmostEqual(
            _rms_db(samples, 3.5, 4.5), baseline, delta=0.2)


class GameAudioTests(unittest.TestCase):
    def test_no_events_constant_base(self):
        self.assertEqual(media.game_audio_volume_expr([]), "0.12")
        self.assertEqual(media.game_audio_volume_expr(None), "0.12")

    def test_smooth_gate_no_hard_step(self):
        expr = media.game_audio_volume_expr(
            [{"events": [{"output_frame": 600}]}])
        self.assertNotIn("between", expr)
        self.assertIn("clip((t-9.200)/0.250,0,1)", expr)
        self.assertIn("clip((10.800-t)/0.250,0,1)", expr)
        self.assertTrue(expr.startswith("0.12+0.04*min(1,"))

    def test_filter_chain_compressor_and_plain_limiter(self):
        chain = media.game_audio_filter([])
        self.assertIn("acompressor=", chain)
        self.assertIn("makeup=1", chain)  # no makeup gain pumping
        self.assertIn("alimiter=limit=0.18:level=0", chain)


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class GameAudioRenderTests(unittest.TestCase):
    def test_gate_ramps_instead_of_stepping(self):
        # Kill at 3.0s (frame 180): gate 2.2..3.8, ramps 0.25s.
        expr = media.game_audio_volume_expr(
            [{"events": [{"output_frame": 180}]}])
        samples = _run_graph(
            f"[0:a]volume='{expr}':eval=frame[a]",
            ["sine=frequency=220:sample_rate=48000:duration=6"])
        base = _rms_db(samples, 0.4, 1.4)
        kill = _rms_db(samples, 2.7, 3.3)
        self.assertAlmostEqual(
            kill - base,
            _db(media.GAME_AUDIO_KILL_VOLUME
                / media.GAME_AUDIO_BASE_VOLUME),
            delta=0.3)
        # Inside the entry ramp the level is part-way, not the
        # full kill level a hard gate would have produced.
        ramp = _rms_db(samples, 2.2, 2.45)
        self.assertGreater(ramp, base + 0.2)
        self.assertLess(ramp, kill - 0.3)

    def test_compressor_tames_peaks_quiet_untouched(self):
        tone = ["sine=frequency=220:sample_rate=48000:duration=3"]
        # Loud game audio: gated peak 0.12, above the 0.06
        # compressor threshold -> peaks pulled down.
        plain = _run_graph(
            "[0:a]volume=8,volume=0.12[a]", tone)
        tamed = _run_graph(
            f"[0:a]volume=8,{media.game_audio_filter([])}[a]", tone)
        self.assertLess(
            _rms_db(tamed, 1.0, 2.5), _rms_db(plain, 1.0, 2.5) - 1.5)
        # Quiet game audio stays below threshold: unchanged.
        quiet_plain = _run_graph("[0:a]volume=0.12[a]", tone)
        quiet_tamed = _run_graph(
            f"[0:a]{media.game_audio_filter([])}[a]", tone)
        self.assertAlmostEqual(
            _rms_db(quiet_tamed, 1.0, 2.5),
            _rms_db(quiet_plain, 1.0, 2.5), delta=0.3)


class BoundaryJoinTests(unittest.TestCase):
    def test_join_has_no_silence_or_fade(self):
        parts, final = media.audio_boundary_join_parts(
            ["a0", "a1", "a2"])
        joined = ";".join(parts)
        for banned in ("apad", "acrossfade", "afade", "anullsrc"):
            self.assertNotIn(banned, joined)
        self.assertEqual(final, "xa2")
        self.assertEqual(
            media.audio_boundary_join_parts(["a0"]), ([], "a0"))
        with self.assertRaises(media.MediaError):
            media.audio_boundary_join_parts([])
        with self.assertRaises(media.MediaError):
            media.audio_boundary_join_parts(["a0;evil"])

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_no_dropout_at_boundary(self):
        parts, final = media.audio_boundary_join_parts(["a0", "a1"])
        graph = ("[0:a]volume=0.5[a0];[1:a]volume=0.5[a1];"
                 + ";".join(parts) + f";[{final}]anull[a]")
        samples = _run_graph(graph, [
            "sine=frequency=220:sample_rate=48000:duration=2",
            "sine=frequency=330:sample_rate=48000:duration=2"])
        self.assertAlmostEqual(len(samples) / 48000, 4.0, delta=0.02)
        before = _rms_db(samples, 1.85, 2.0)
        # The old silence-padded acrossfade measured -14dB here.
        self.assertAlmostEqual(
            _rms_db(samples, 2.0, 2.05), before, delta=1.0)
        self.assertAlmostEqual(
            _rms_db(samples, 2.05, 2.15), before, delta=1.0)


class MixPartsTests(unittest.TestCase):
    def test_mix_structure(self):
        parts = media.audio_mix_parts(
            "xa1", "2:a", 12.5,
            shots=[{"events": [{"output_frame": 300}]}],
            music_envelope=[(6.0, 0.1856), (12.5, 0.4032)],
            duck_events=[{"time": 5.0, "depth": 0.35}],
            fade_filter=",afade=t=out:st=11.3:d=1.2:curve=hsin")
        joined = ";".join(parts)
        self.assertIn("loudnorm=I=-14:TP=-1.0:LRA=11", joined)
        self.assertIn("alimiter=limit=0.89:level=0", joined)
        self.assertIn("acompressor=", joined)
        self.assertIn("max(0.7079,", joined)  # duck floor
        for banned in ("lowpass", "acrossfade", "apad", "anullsrc",
                       "sidechain", "dynaudnorm"):
            self.assertNotIn(banned, joined)
        self.assertTrue(joined.endswith("[a]"))
        self.assertEqual(media.AUDIO_TARGET_LUFS, -14.0)
        self.assertIn("level=0", media.loudness_filter())
        self.assertIn("level=0", media.FINAL_LIMITER)

    def test_mix_rejects_bad_input(self):
        with self.assertRaises(media.MediaError):
            media.audio_mix_parts("g;evil", "1:a", 10)
        with self.assertRaises(media.MediaError):
            media.audio_mix_parts("g", "1:a", 0)
        with self.assertRaises(media.MediaError):
            media.audio_mix_parts("g", "1:a", 10,
                                  fade_filter="afade=t=out")
        with self.assertRaises(media.MediaError):
            media.audio_mix_parts("g", "1:a", 10,
                                  fade_filter=",afade=x;[evil]")


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class MixRenderTests(unittest.TestCase):
    def test_mix_lands_near_minus14_lufs_with_headroom(self):
        parts = media.audio_mix_parts(
            "0:a", "1:a", 6.0,
            shots=[{"events": [{"output_frame": 180}]}],
            duck_events=[{"time": 3.0, "depth": 0.35}])
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "mix.wav"
            subprocess.run(
                [FFMPEG, "-v", "error", "-nostdin",
                 "-f", "lavfi", "-i",
                 "sine=frequency=110:sample_rate=48000:duration=6",
                 "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=48000:duration=6",
                 "-filter_complex", ";".join(parts),
                 "-map", "[a]", "-c:a", "pcm_s16le",
                 "-ar", "48000", "-ac", "2", str(out)],
                check=True, capture_output=True)
            loudness = media.measure_loudness_lufs(out, FFMPEG)
            self.assertIsNotNone(loudness)
            # Single-pass loudnorm lands ~1.3dB hot on this mix
            # family; correct_loudness closes the rest.  The mix
            # itself must already be in the -14 neighbourhood.
            self.assertGreaterEqual(loudness, -16.0)
            self.assertLessEqual(loudness, -12.0)

    def test_correct_loudness_linear_to_minus14(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "candidate.mp4"
            subprocess.run(
                [FFMPEG, "-v", "error", "-nostdin",
                 "-f", "lavfi", "-i", "color=s=320x180:r=30:d=6",
                 "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=48000:duration=6",
                 "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-af", "volume=4dB",
                 "-c:a", "aac", "-shortest", str(path)],
                check=True, capture_output=True)
            before = media.measure_loudness_lufs(path, FFMPEG)
            self.assertIsNotNone(before)
            qa = media.correct_loudness(path, FFMPEG)
            after = media.measure_loudness_lufs(path, FFMPEG)
            self.assertIsNotNone(after)
            self.assertLessEqual(abs(after - (-14.0)), 1.0,
                                 (before, qa, after))


if __name__ == "__main__":
    unittest.main()
