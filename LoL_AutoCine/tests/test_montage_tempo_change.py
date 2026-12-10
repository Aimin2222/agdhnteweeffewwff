"""Tempo-changing song support (tempo-change-design.md).

New tests only; existing test files are untouched. Covers:
- steady 120 BPM click track: identical BPM/beats to the old
  analyze_pcm() (within rounding), tempo_map == (),
- 120 -> 160 BPM at 10s: change detected within +/-1s, beat spacing
  ~0.50s before and ~0.375s after,
- 100 -> 140 BPM at 10s: same shape (spacing ~0.60s / ~0.43s),
- gradual 120 -> 140 BPM over 20s: no change detected (falls back
  to the steady result, never a wrong silent grid),
- steady 160 BPM: no false change (tempo_map == ()); the steady path
  itself still reads it as 80 BPM, exactly as the old code did -- that
  pre-existing steady octave misread is out of scope for v1 (see the
  design doc section 7), the point here is that the dynamic detector
  does not invent a change,
- edges: silent PCM and <4s PCM still raise PlanError,
- regression: the existing pulses() style fixture (20s) stays steady.

Synthetic click tracks are built in-test with numpy (no audio files):
a click is a 30ms 1000Hz burst, amplitude 0.9, at each beat time.
"""
import unittest

import numpy as np

from montage_studio.music import analyze_pcm
from montage_studio.planner import PlanError

RATE = 11025


def _clicks(segments, total=20.0):
    """Mono float32 PCM: clicks at the given BPM per (start, end, bpm)."""
    y = np.zeros(int(total * RATE), dtype=np.float32)
    for s, e, bpm in segments:
        t = s
        while t < e:
            i = int(t * RATE); n = int(0.03 * RATE)
            tt = np.arange(n) / RATE
            y[i:i + n] += (0.9 * np.sin(2 * np.pi * 1000 * tt)).astype(np.float32)
            t += 60.0 / bpm
    return np.clip(y, -1, 1)


def _gradual(total=20.0, b0=120.0, b1=140.0):
    """Clicks whose BPM drifts linearly from b0 to b1 over the track."""
    y = np.zeros(int(total * RATE), dtype=np.float32)
    t = 0.0
    while t < total:
        bpm = b0 + (b1 - b0) * (t / total)
        i = int(t * RATE); n = int(0.03 * RATE)
        tt = np.arange(n) / RATE
        y[i:i + n] += (0.9 * np.sin(2 * np.pi * 1000 * tt)).astype(np.float32)
        t += 60.0 / bpm
    return np.clip(y, -1, 1)


def _pulses(rate=RATE, sec=20):
    """Same shape as the existing test fixture: 110Hz decaying pulses
    every 0.5s (120 BPM) over a 220Hz sine."""
    t = np.arange(rate * sec) / rate
    return .13 * np.sin(2 * np.pi * 220 * t) + .62 * np.sin(2 * np.pi * 110 * t) * np.exp(-(t % .5) * 60)


def _median_gap(beats, lo, hi):
    beats = np.array(beats)
    gaps = np.diff(beats)
    sel = gaps[(beats[:-1] >= lo) & (beats[:-1] < hi)]
    return float(np.median(sel)) if len(sel) else float("nan")


class SteadyTempoTestCase(unittest.TestCase):
    def test_steady_120_matches_old_result(self):
        # Old analyze_pcm() (verified by central): 120.273 BPM,
        # confidence 0.9845, 40 beats. The factored onset envelope must
        # not change the steady path at all.
        m = analyze_pcm(_clicks([(0, 20, 120)], 20))
        self.assertAlmostEqual(m.bpm, 120.273, delta=0.01)
        self.assertAlmostEqual(m.confidence, 0.9845, delta=0.001)
        self.assertEqual(len(m.beats), 40)
        self.assertEqual(m.tempo_map, ())
        self.assertTrue(all(b > a for a, b in zip(m.beats, m.beats[1:])))
        self.assertTrue(all(b - a >= 0.12 for a, b in zip(m.beats, m.beats[1:])))

    def test_steady_120_pulses_fixture(self):
        m = analyze_pcm(_pulses())
        self.assertAlmostEqual(m.bpm, 120, delta=2)
        self.assertEqual(m.tempo_map, ())

    def test_steady_160_no_false_change(self):
        # The dynamic detector must not invent a change on a steady
        # track. (The steady path itself still reads 160 BPM clicks as
        # 80 BPM, exactly as the old code did -- a pre-existing steady
        # octave misread, out of scope for v1. See design doc section 7.)
        m = analyze_pcm(_clicks([(0, 20, 160)], 20))
        self.assertEqual(m.tempo_map, ())
        self.assertAlmostEqual(m.bpm, 80.182, delta=0.5)
        self.assertEqual(len(m.beats), 27)


class TempoChangeTestCase(unittest.TestCase):
    def _check_change(self, segments, total, change_at, bpm_before,
                      bpm_after, gap_before, gap_after):
        m = analyze_pcm(_clicks(segments, total))
        self.assertEqual(len(m.tempo_map), 2, f"tempo_map={m.tempo_map}")
        self.assertAlmostEqual(m.tempo_map[0][0], 0.0)
        self.assertAlmostEqual(m.tempo_map[0][1], bpm_before, delta=2.0)
        self.assertAlmostEqual(m.tempo_map[1][0], change_at, delta=1.0)
        self.assertAlmostEqual(m.tempo_map[1][1], bpm_after, delta=2.0)
        self.assertTrue(all(b > a for a, b in zip(m.beats, m.beats[1:])))
        self.assertTrue(all(b - a >= 0.12 for a, b in zip(m.beats, m.beats[1:])))
        self.assertGreaterEqual(len(m.beats), 4)
        self.assertAlmostEqual(_median_gap(m.beats, 0, change_at - 1),
                               gap_before, delta=0.03)
        self.assertAlmostEqual(_median_gap(m.beats, change_at + 1, total),
                               gap_after, delta=0.03)
        return m

    def test_120_to_160_at_10s(self):
        m = self._check_change([(0, 10, 120), (10, 20, 160)], 20, 10,
                               120.3, 158.3, 0.50, 0.375)
        # The longest segment (10-20s) sets the reported BPM.
        self.assertAlmostEqual(m.bpm, 158.3, delta=2.0)

    def test_100_to_140_at_10s(self):
        self._check_change([(0, 10, 100), (10, 20, 140)], 20, 10,
                           100.2, 139.9, 0.60, 0.43)

    def test_gradual_drift_falls_back(self):
        # A slow drift must never be reported as a step change: no
        # tempo map, just the steady result (no wrong silent grid).
        m = analyze_pcm(_gradual())
        self.assertEqual(m.tempo_map, ())
        self.assertGreaterEqual(len(m.beats), 4)
        self.assertTrue(60 <= m.bpm <= 200)


class EdgeTestCase(unittest.TestCase):
    def test_silent_pcm_raises(self):
        with self.assertRaises(PlanError):
            analyze_pcm(np.zeros(RATE * 5))

    def test_short_pcm_raises(self):
        with self.assertRaises(PlanError):
            analyze_pcm(_clicks([(0, 3, 120)], 3))

    def test_nonfinite_pcm_raises(self):
        y = _clicks([(0, 20, 120)], 20)
        y[100] = np.nan
        with self.assertRaises(PlanError):
            analyze_pcm(y)


if __name__ == "__main__":
    unittest.main()
