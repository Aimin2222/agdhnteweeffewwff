"""fix236: game-audio crackle -- finished-mix QA tool,
LUFS raise caps + crackle block, shot-boundary zero-cross
shift (no fade).  Synthetic calibration: clean material
must not warn, clipped/squashed/crackle/echo/step/drift
material must warn by name, and no report ever declares
the mix clean (ear_check_required always)."""
import inspect
import math
import random
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import audio_qa236 as qa
from montage_studio import one_click as oc

R = 48000


def _music(dur=4.0, amp=0.35):
    out = []
    for i in range(int(R * dur)):
        t = i / R
        beat = 0.55 + 0.45 * math.exp(-((t % 0.5)) * 8)
        out.append(amp * beat * (
            0.6 * math.sin(2 * math.pi * 220 * t)
            + 0.3 * math.sin(2 * math.pi * 331 * t)
            + 0.2 * math.sin(2 * math.pi * 554 * t)))
    return out


def _bursts(dur=4.0, amp=0.3):
    out = [0.0] * int(R * dur)
    for start in (0.2, 0.83, 1.37, 2.11, 2.9, 3.44):
        for i in range(int(R * 0.12)):
            t = i / R
            out[int(start * R) + i] += (
                amp * math.exp(-t * 30)
                * math.sin(2 * math.pi * 900 * t))
    return out


def _clean():
    return [a + b for a, b in zip(_music(), _bursts())]


def _names(report):
    return [w["name"] for w in report["warnings"]]


class AnalyzeSamples(unittest.TestCase):
    def test_clean_no_warning_but_ear_check_required(self):
        r = qa.analyze_samples(_clean(), R,
                               boundaries_s=[2.0])
        self.assertEqual(r["warnings"], [])
        self.assertFalse(r["degraded"])
        self.assertFalse(r["crackle_detected"])
        self.assertTrue(r["ear_check_required"])
        self.assertEqual(
            r["status"],
            "no_threshold_exceeded_ear_check_required")
        self.assertIsNone(r["drift"]["lag_ms"])

    def test_clipped_warns_by_name(self):
        sig = [max(-1.0, min(1.0, v * 2.6))
               for v in _clean()]
        r = qa.analyze_samples(sig, R)
        self.assertIn("audio_clip_rate_high", _names(r))
        self.assertIn("audio_near_full_scale_high",
                      _names(r))
        self.assertTrue(r["crackle_detected"])
        self.assertTrue(r["degraded"])

    def test_limiter_squashed_pinned_windows(self):
        sig = [max(-0.841, min(0.841, v * 2.2))
               for v in _clean()]
        r = qa.analyze_samples(sig, R)
        self.assertGreater(
            r["ceiling_pinned_window_pct"], 2.0)
        self.assertIn("audio_ceiling_pinned_windows_high",
                      _names(r))

    def test_crackle_bursts_large_delta(self):
        random.seed(236)
        sig = _clean()
        for s in (0.5, 1.1, 1.7, 2.3, 2.9, 3.5):
            for i in range(int(R * 0.004)):
                sig[int(s * R) + i] = random.uniform(-1, 1)
        r = qa.analyze_samples(sig, R)
        self.assertGreater(r["large_delta_per_s"], 10.0)
        self.assertIn("audio_large_delta_rate_high",
                      _names(r))

    def test_true_peak_threshold(self):
        r = qa.analyze_samples(_clean(), R,
                               true_peak_dbtp=-0.2)
        self.assertIn("audio_true_peak_high", _names(r))

    def test_double_echo_suspected_at_lag(self):
        base = _bursts(amp=0.5)
        echo = list(base)
        lag = int(R * 0.08)
        for i in range(len(base) - lag):
            echo[i + lag] += 0.7 * base[i]
        r = qa.analyze_samples(echo, R)
        self.assertIn("audio_double_suspected", _names(r))
        self.assertAlmostEqual(
            r["double_proxy"]["lag_ms"], 80.0, delta=10.0)
        clean = qa.analyze_samples(base, R)
        self.assertNotIn("audio_double_suspected",
                         _names(clean))

    def test_periodic_am_not_double_suspected(self):
        # smooth periodic material: envelope autocorr is
        # high at small lag but onset crest is low; must
        # not raise a doubled-audio suspicion.
        sig = [0.3 * math.sin(2 * math.pi * 220 * i / R)
               + 0.2 * math.sin(2 * math.pi * 880 * i / R)
               * (0.5 + 0.5 * math.sin(
                   2 * math.pi * 2 * i / R))
               for i in range(R * 4)]
        r = qa.analyze_samples(sig, R)
        self.assertLess(r["double_proxy"]["onset_crest"],
                        4.0)
        self.assertNotIn("audio_double_suspected",
                         _names(r))

    def test_boundary_step_and_rms_jump(self):
        sig = (_music(amp=0.15)[:2 * R]
               + [v + 0.6 for v in _music(amp=0.15)[2 * R:]])
        r = qa.analyze_samples(sig, R, boundaries_s=[2.0])
        self.assertIn("audio_boundary_step_high",
                      _names(r))
        self.assertIn("audio_boundary_rms_jump_high",
                      _names(r))
        b = r["boundaries"][0]
        self.assertGreater(b["step"], 0.35)
        self.assertGreater(b["rms_ratio_db"], 18.0)

    def test_drift_vs_reference(self):
        ref = _bursts(amp=0.5)
        delayed = [0.0] * int(R * 0.12) + ref[:-int(R * 0.12)]
        r = qa.analyze_samples(delayed, R,
                               reference_samples=ref)
        self.assertAlmostEqual(r["drift"]["lag_ms"], 120.0,
                               delta=10.0)
        self.assertIn("audio_drift_suspected", _names(r))
        same = qa.analyze_samples(ref, R,
                                  reference_samples=ref)
        self.assertAlmostEqual(same["drift"]["lag_ms"], 0.0,
                               delta=10.0)
        self.assertNotIn("audio_drift_suspected",
                         _names(same))

    def test_unmeasured_never_clean(self):
        r = qa.analyze_samples([], R)
        self.assertFalse(r["measurable"])
        self.assertTrue(r["degraded"])
        self.assertTrue(r["ear_check_required"])
        self.assertIn("audio_qa_unmeasured", _names(r))


class AnalyzeFileCli(unittest.TestCase):
    def _write_wav(self, path, sig):
        import array
        frames = array.array(
            "h", [int(max(-1.0, min(1.0, v)) * 32767)
                  for v in sig for _ in (0, 1)])
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(R)
            wf.writeframes(frames.tobytes())

    def test_file_and_cli_exit_codes(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg absent")
        with tempfile.TemporaryDirectory() as td:
            clean = Path(td) / "clean.wav"
            clipped = Path(td) / "clipped.wav"
            self._write_wav(clean, _clean())
            self._write_wav(
                clipped,
                [max(-1.0, min(1.0, v * 2.6))
                 for v in _clean()])
            r = qa.analyze_file(clean, boundaries_s=[2.0])
            self.assertTrue(r["measurable"])
            self.assertTrue(r["ear_check_required"])
            self.assertEqual(
                qa.main([str(clean), "--boundaries", "2.0"]),
                0)
            self.assertEqual(qa.main([str(clipped)]), 2)
            self.assertEqual(
                qa.main([str(Path(td) / "missing.wav")]), 1)


class LufsCaps236(unittest.TestCase):
    def test_production_caps_bound_game_and_limiter(self):
        adj = oc._lufs_remix_adjust(
            -24.6, -16.0, 1.0, bgm_cut_available_db=0.0,
            max_game_gain_db=(
                oc.FIX236_LUFS_MAX_GAME_GAIN_DB_PER_REMIX),
            max_limiter_extra_db=(
                oc.FIX236_LUFS_MAX_LIMITER_EXTRA_DB))
        self.assertEqual(adj["game_gain_db"], 2.0)
        self.assertEqual(adj["limiter_extra_db"], 1.0)
        self.assertEqual(
            oc.FIX236_LUFS_MAX_GAME_GAIN_DB_TOTAL, 3.0)

    def test_crackle_blocks_raise_not_cut(self):
        adj = oc._lufs_remix_adjust(
            -20.0, -16.0, -2.0, bgm_cut_available_db=5.0,
            crackle_detected=True)
        self.assertTrue(adj["blocked_crackle"])
        self.assertEqual(adj["game_gain_db"], 0.0)
        self.assertEqual(adj["bgm_cut_delta_db"], 0.0)
        loud = oc._lufs_remix_adjust(
            -12.0, -16.0, -2.0, crackle_detected=True)
        self.assertFalse(loud["blocked_crackle"])
        self.assertLess(loud["game_gain_db"], 0.0)

    def test_mix_wiring_caps_and_degraded_names(self):
        src = inspect.getsource(oc._mix_bgm_with_game_audio)
        self.assertIn("FIX236_LUFS_MAX_GAME_GAIN_DB_TOTAL",
                      src)
        self.assertIn("lufs_raise_blocked_crackle236", src)
        self.assertIn("[AUDIO-QA236] final", src)
        self.assertIn("audio_qa236_", src)
        self.assertIn("ear_check_required=true", src)


class BoundaryShift236(unittest.TestCase):
    def test_shift_reduces_step_no_fade(self):
        # prev ends high, next starts low at centre; a few
        # ms later both cross near zero.
        rate = R
        n = int(rate * 0.02)
        centre = n // 2
        prev, nxt = [], []
        for i in range(n):
            t = (i - centre) / rate
            prev.append(0.8 * math.cos(
                2 * math.pi * 100 * t))
            nxt.append(-0.8 * math.cos(
                2 * math.pi * 100 * t))
        k, step0, step1 = oc._boundary_step_shift236(
            prev, nxt, rate, centre, centre,
            int(rate * 0.005), channels=1)
        self.assertNotEqual(k, 0)
        self.assertLess(step1, step0)
        self.assertLess(step1, 0.35)

    def test_assembly_wiring_no_afade_added(self):
        src = inspect.getsource(oc._build_game_audio_track)
        self.assertIn("_shot_boundary_shifts236", src)
        self.assertIn("fix236_boundary_shifts", src)
        helper = inspect.getsource(
            oc._shot_boundary_shifts236)
        self.assertNotIn("afade", helper)
        self.assertIn("no fade added", helper)


if __name__ == "__main__":
    unittest.main()
