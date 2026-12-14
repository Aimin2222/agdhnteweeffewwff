"""Camera smoothness (prediction + filter), recording ratio cap,
and importance-scaled shot lengths.  Synthetic data only."""
import math
import unittest

from core.camera import (OFFSET_FILTER_TAU, PREDICT_LEAD_CAP_SECONDS,
                         ema_alpha, ema_step, predict_lead_seconds)
from montage_studio.planner import (FINALE_POST_SECONDS, Preferences,
                                   importance_lengths)
from montage_studio.production_render import cutaway_ranges, protected_ranges


class PredictLeadTests(unittest.TestCase):
    def test_no_latency_no_prediction(self):
        self.assertEqual(predict_lead_seconds(0.0), 0.0)
        self.assertEqual(predict_lead_seconds(-5.0), 0.0)
        self.assertEqual(predict_lead_seconds(float("nan")), 0.0)
        self.assertEqual(predict_lead_seconds(None), 0.0)

    def test_measured_latency_becomes_lead(self):
        # PC-measured API waits were 25-45ms.
        self.assertAlmostEqual(predict_lead_seconds(25.0), 0.025)
        self.assertAlmostEqual(predict_lead_seconds(45.0), 0.045)

    def test_spike_is_capped(self):
        self.assertEqual(predict_lead_seconds(500.0),
                         PREDICT_LEAD_CAP_SECONDS)
        self.assertLessEqual(PREDICT_LEAD_CAP_SECONDS, 0.06)


class FilterTests(unittest.TestCase):
    def test_alpha_frame_rate_independent(self):
        # Two half steps land where one full step lands.
        one = ema_step(0.0, 100.0, 0.1, OFFSET_FILTER_TAU)
        half = ema_step(ema_step(0.0, 100.0, 0.05, OFFSET_FILTER_TAU),
                        100.0, 0.05, OFFSET_FILTER_TAU)
        self.assertAlmostEqual(one, half, places=9)

    def test_step_reaches_63_percent_in_tau(self):
        value = ema_step(0.0, 1.0, OFFSET_FILTER_TAU, OFFSET_FILTER_TAU)
        self.assertAlmostEqual(value, 1.0 - math.exp(-1.0), places=9)

    def test_jitter_is_attenuated(self):
        # Alternating +/-10 jitter at 60Hz around 0: the filtered
        # value must stay far inside the raw swing.
        value = 0.0
        for i in range(240):
            target = 10.0 if i % 2 == 0 else -10.0
            value = ema_step(value, target, 1.0 / 60.0, OFFSET_FILTER_TAU)
        self.assertLess(abs(value), 1.5)

    def test_alpha_bounds(self):
        self.assertEqual(ema_alpha(0.0, 0.1), 1.0)
        self.assertGreater(ema_alpha(1.0 / 144.0, OFFSET_FILTER_TAU), 0.0)
        self.assertLess(ema_alpha(1.0 / 144.0, OFFSET_FILTER_TAU), 0.1)


def _shot(n, at, finale_tail=False):
    return {"output_start": 0, "output_end": n,
            "finale_tail": finale_tail,
            "events": [{"output_frame": at, "role": "kill"}]}


class RecordingRatioTests(unittest.TestCase):
    def test_normal_shot_recording_about_seventy_percent(self):
        shot = _shot(216, 120)  # 3.6s, kill at 2.0s
        protected = sum(b - a for a, b in protected_ranges(shot))
        cutaway = sum(b - a for a, b in cutaway_ranges(shot))
        self.assertLessEqual(protected + cutaway, 216)
        self.assertGreaterEqual(protected / 216, 0.70)
        self.assertLessEqual(cutaway / 216, 0.30)

    def test_long_shot_cutaway_capped_at_thirty_percent(self):
        shot = _shot(600, 300)  # 10s non-finale
        cutaway = sum(b - a for a, b in cutaway_ranges(shot))
        self.assertLessEqual(cutaway, int(600 * 0.30) + 12)

    def test_finale_tail_exempt_from_cap(self):
        shot = _shot(600, 120, finale_tail=True)
        ranges = cutaway_ranges(shot)
        self.assertEqual(ranges[-1][1], 600)
        self.assertGreater(sum(b - a for a, b in ranges), 180)


class ImportanceLengthTests(unittest.TestCase):
    def setUp(self):
        self.prefs = Preferences()

    def test_single_kill_standard_lengths_fix63(self):
        # fix63 standard take: pre 1.5s / post 1.2s.
        pre, post = importance_lengths(["kill"], self.prefs)
        self.assertAlmostEqual(pre, 1.5)
        self.assertEqual(post, 1.2)

    def test_multi_kill_longer(self):
        pre, post = importance_lengths(["kill", "kill"], self.prefs)
        self.assertGreater(pre, self.prefs.pre)
        self.assertGreater(post, self.prefs.post)

    def test_assist_only_shorter(self):
        pre, post = importance_lengths(["assist"], self.prefs)
        self.assertLess(pre, self.prefs.pre)
        self.assertLess(post, self.prefs.post)

    def test_finale_tail_fix63(self):
        _pre, post = importance_lengths(["kill"], self.prefs,
                                        is_finale=True)
        self.assertEqual(post, FINALE_POST_SECONDS)


if __name__ == "__main__":
    unittest.main()
