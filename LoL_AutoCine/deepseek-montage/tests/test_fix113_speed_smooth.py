"""fix113: render speed, beat-grid extension, diversity retry."""
import inspect
import unittest

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


class BeatGridExtensionTest(unittest.TestCase):
    def test_grid_extends_to_segment_end(self):
        # montage_11: beats_in stopped at 53.12 of a 57.3s
        # segment; finale kill measured 4135ms off-grid.
        beats = [round(i * 0.3, 3) for i in range(178)]
        down = beats[::4]
        b2, d2 = oc._extend_beat_grid(beats, down, 57.3)
        self.assertGreaterEqual(b2[-1], 57.0)
        self.assertGreaterEqual(d2[-1], 56.0)
        self.assertEqual(b2[:len(beats)], beats)

    def test_no_extension_when_grid_covers(self):
        beats = [round(i * 0.3, 3) for i in range(200)]
        b2, _ = oc._extend_beat_grid(beats, beats[::4], 57.3)
        self.assertEqual(b2, beats)

    def test_build_music_segment_extends(self):
        analysis = {"duration": 90.0, "bpm": 200.0,
                    "beats": [round(i * 0.3, 3) for i in range(285)],
                    "downbeats": [round(i * 1.2, 3)
                                  for i in range(72)],
                    "energy_curve": [0.5] * 180}
        seg = oc.build_music_segment(analysis, 32.32, 57.3)
        self.assertGreaterEqual(seg["beats_in"][-1], 57.0)
        self.assertGreaterEqual(seg["downbeats_in"][-1], 56.0)


class RenderSpeedTest(unittest.TestCase):
    def test_intermediates_fast_final_unchanged(self):
        src = inspect.getsource(oc)
        # no hardcoded medium intermediates left
        self.assertNotIn('"-preset", "medium"', src)
        # final grade still cfg crf/preset
        self.assertIn('"-crf", str(cfg["crf"])', src)

    def test_bloom_half_res(self):
        parts, label, _ = oc._grade_filter_parts(
            dict(oc.DEFAULT_CONFIG, ai_beat_pulse=0.5),
            [i * 0.3 for i in range(20)], 60, "[vf]")
        joined = ";".join(parts)
        self.assertIn("scale=iw/2:ih/2,gblur", joined)
        self.assertEqual(label, "[vgraded]")

    def test_minterpolate_below_098(self):
        src = inspect.getsource(oc._apply_speed_ramp_per_segment)
        self.assertIn("speed < 0.98", src)

    def test_shot_hash_changes_with_boost(self):
        cfg = dict(oc.DEFAULT_CONFIG)
        shot = {"shot_id": "shot-001", "ai_contrast": 1.05}
        h1 = oc._shot_render_hash(shot, cfg)
        shot2 = dict(shot, ai_contrast=1.17, critic_boosted=True)
        self.assertNotEqual(h1, oc._shot_render_hash(shot2, cfg))
        self.assertEqual(h1, oc._shot_render_hash(dict(shot), cfg))

    def test_xfade_grade_param(self):
        sig = inspect.signature(oc._xfade_chain)
        self.assertIn("grade", sig.parameters)


class DiversityRetryTest(unittest.TestCase):
    def test_retry_on_preset_and_effect_same(self):
        src = inspect.getsource(ad)
        self.assertIn("camera_presetと", src)
        # color no longer required to match for the retry
        block = src[src.index("fix113: montage_11"):]
        block = block[:block.index("continue")]
        self.assertNotIn("skillshot_color\")\n                            == _prev",
                         block)


if __name__ == "__main__":
    unittest.main()
