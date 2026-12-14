"""fix57: downbeat-spaced beat frames must not yield ~25 BPM."""
import unittest

from montage_studio.presentation import judge_slow_motion


class BpmRangeTest(unittest.TestCase):
    def test_downbeat_frames_do_not_record_tiny_bpm(self):
        # Frames every ~2.36s (downbeats at true ~100 BPM).
        frames = [round(i * 2.36 * 60) for i in range(20)]
        got = judge_slow_motion(
            is_final=True, climax_aligned=True, multi_kill=False,
            kill_count=1, energy=0.9, tier="hot", motion=0.5, bpm=25.4, beat_frames=frames,
            downbeat_frames=frames, kill_output_frame=frames[5],
            pre_seconds=3.0, post_seconds=1.5, min_speed=0.45)
        self.assertTrue(got["bpm"] is None or 30.0 <= got["bpm"] <= 300.0)

    def test_normal_bpm_kept(self):
        frames = [round(i * 0.6 * 60) for i in range(40)]
        got = judge_slow_motion(
            is_final=True, climax_aligned=True, multi_kill=False,
            kill_count=1, energy=0.9, tier="hot", motion=0.5, bpm=100.0, beat_frames=frames,
            downbeat_frames=frames[::4], kill_output_frame=frames[10],
            pre_seconds=3.0, post_seconds=1.5, min_speed=0.45)
        self.assertEqual(got["bpm"], 100.0)


if __name__ == "__main__":
    unittest.main()
