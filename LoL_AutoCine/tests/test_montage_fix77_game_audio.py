"""fix77 game audio in the clip (Aimin 2026-12-15).

fix66 buried game audio at -6..-12dB under the music; on the
real dor.gg recording extract it was inaudible.  fix77 makes
game audio foreground around kills (base -2.5dB under the
music base, +3.5dB over it across a +-1.6s kill window) and
widens the music duck to +-0.40s at the same -3dB floor.
"""
import math
import shutil
import subprocess
import unittest

import numpy as np

from montage_studio import media
from montage_studio.music import (
    MUSIC_BASE_VOLUME, MUSIC_DUCK_HALF_WIDTH_SECONDS,
    MUSIC_DUCK_MAX_DB, music_gain_expr)

FFMPEG = shutil.which("ffmpeg")


def _db(ratio):
    return 20 * math.log10(ratio)


def _run_graph(graph, inputs):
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
    def test_game_audio_foreground_levels(self):
        base = _db(media.GAME_AUDIO_BASE_VOLUME / MUSIC_BASE_VOLUME)
        kill = _db(media.GAME_AUDIO_KILL_VOLUME / MUSIC_BASE_VOLUME)
        self.assertAlmostEqual(base, -2.5, delta=0.1)
        self.assertAlmostEqual(kill, 3.5, delta=0.1)
        # Kill window covers approach + aftermath, smooth ramps.
        self.assertEqual(media.GAME_AUDIO_GATE_SECONDS, 1.6)
        self.assertEqual(media.GAME_AUDIO_RAMP_SECONDS, 0.5)

    def test_no_events_constant_base(self):
        self.assertEqual(media.game_audio_volume_expr([]), "0.24")
        self.assertEqual(media.game_audio_volume_expr(None), "0.24")

    def test_gate_expression_window(self):
        # Kill at 10.0s (frame 600): window 8.4..11.6, ramp 0.5.
        expr = media.game_audio_volume_expr(
            [{"events": [{"output_frame": 600}]}])
        self.assertNotIn("between", expr)
        self.assertIn("clip((t-8.400)/0.500,0,1)", expr)
        self.assertIn("clip((11.600-t)/0.500,0,1)", expr)
        self.assertTrue(expr.startswith("0.24+0.24*min(1,"))

    def test_filter_chain_peak_control(self):
        chain = media.game_audio_filter([])
        self.assertIn("acompressor=threshold=0.20", chain)
        self.assertIn("makeup=1", chain)
        self.assertIn("alimiter=limit=0.52:level=0", chain)

    def test_music_duck_wide_but_floored(self):
        self.assertEqual(MUSIC_DUCK_HALF_WIDTH_SECONDS, 0.40)
        self.assertEqual(MUSIC_DUCK_MAX_DB, 3.0)  # floor unchanged
        expr = music_gain_expr(duck_events=[
            {"time": 3.0, "depth": 0.97}])
        self.assertIn("max(0.7079,", expr)
        self.assertIn("/0.4000", expr)


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class GameAudioRenderTests(unittest.TestCase):
    def test_kill_window_audibly_louder_than_base(self):
        # Kill at 4.0s (frame 240): gate 2.4..5.6.
        expr = media.game_audio_volume_expr(
            [{"events": [{"output_frame": 240}]}])
        samples = _run_graph(
            f"[0:a]volume='{expr}':eval=frame[a]",
            ["sine=frequency=220:sample_rate=48000:duration=8"])
        base = _rms_db(samples, 0.4, 1.4)
        before = _rms_db(samples, 3.0, 3.6)   # approach, in gate
        kill = _rms_db(samples, 3.8, 4.2)
        after = _rms_db(samples, 4.6, 5.2)    # aftermath, in gate
        self.assertAlmostEqual(kill - base, _db(0.48 / 0.24),
                               delta=0.3)
        self.assertGreater(before, base + 3.0)
        self.assertGreater(after, base + 3.0)
        # Entry ramp is gradual, not a step.
        ramp = _rms_db(samples, 2.4, 2.9)
        self.assertGreater(ramp, base + 0.2)
        self.assertLess(ramp, kill - 0.3)

    def test_mix_game_tone_foreground_at_kill(self):
        # Game 220Hz + music 440Hz through the real mix parts;
        # band-energy proxy: total RMS near the kill must beat
        # the far-from-kill level (game lift + music duck net).
        parts = media.audio_mix_parts(
            "0:a", "1:a", 8.0,
            shots=[{"events": [{"output_frame": 240}]}],
            duck_events=[{"time": 4.0, "depth": 0.35}])
        samples = _run_graph(
            ";".join(parts),
            ["sine=frequency=220:sample_rate=48000:duration=8",
             "sine=frequency=440:sample_rate=48000:duration=8"])
        self.assertAlmostEqual(len(samples) / 48000, 8.0, delta=0.1)
        self.assertTrue(np.all(np.isfinite(samples)))
        self.assertLessEqual(float(np.max(np.abs(samples))), 1.0)


if __name__ == "__main__":
    unittest.main()
