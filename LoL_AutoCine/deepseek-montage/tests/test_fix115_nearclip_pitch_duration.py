"""fix115: nearClip object-erase, pitch 25-65, duration integrity.

montage_12 evidence: filmed shots held only 32-71 video packets
(9.5-18.8 effective fps, enforceFrameRate=False + lossless vp9),
video streams ended 0.5-1.3s before the audio/format duration,
declared shot durations followed the format duration, and the
xfade join shrank 57.28s -> 47.98s.  Pitch was clamped 40-60 so
the camera never descended (all shots 42-52deg).
"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from montage_studio import camera_presets, one_click, replay_film


class NearClipValuesTest(unittest.TestCase):
    def test_raises_near_to_300(self):
        self.assertEqual(
            replay_film.near_clip_values(
                {"nearClip": 90.0, "farClip": 10000.0}),
            {"nearClip": 300.0})

    def test_already_erased_no_change(self):
        self.assertEqual(
            replay_film.near_clip_values(
                {"nearClip": 300.0, "farClip": 10000.0}), {})

    def test_far_clip_floor(self):
        self.assertEqual(
            replay_film.near_clip_values(
                {"nearClip": 90.0, "farClip": 2000.0}),
            {"nearClip": 300.0, "farClip": 6000.0})

    def test_broken_pair_dropped(self):
        # farClip so small the pair can never be sane after repair
        # is impossible (floor 6000 > 300), but unreported fields
        # must never be invented.
        self.assertEqual(replay_film.near_clip_values({}), {})
        self.assertEqual(
            replay_film.near_clip_values({"nearClip": "90"}), {})
        self.assertEqual(replay_film.near_clip_values(None), {})


class RecordingRequestTest(unittest.TestCase):
    def test_enforce_frame_rate(self):
        req = replay_film.build_recording_request(
            "C:/tmp/shot.webm", 10.0, 14.4)
        self.assertTrue(req["enforceFrameRate"])


class PitchRangeTest(unittest.TestCase):
    def test_preset_low_angle_reachable(self):
        keys = camera_presets.generate_preset_keys(
            "low_hero", kill_rel=3.0, total_dur=4.4, fps=60,
            dist_mult=1.0, pitch_deg=28.0)
        pitches = [k["pitch"] for k in keys]
        self.assertLess(min(pitches), 35.0)
        self.assertGreaterEqual(min(pitches), 25.0)

    def test_preset_high_crane_reachable(self):
        keys = camera_presets.generate_preset_keys(
            "high_crane", kill_rel=3.0, total_dur=4.4, fps=60,
            dist_mult=1.0, pitch_deg=60.0)
        self.assertGreater(max(k["pitch"] for k in keys), 58.0)

    def test_free_keys_pitch_clamp_25_65(self):
        keys = camera_presets.generate_free_keys(
            [{"beat_offset": 0, "yaw": 0, "pitch": 10,
              "dist": 2000, "easing": "linear"},
             {"beat_offset": 8, "yaw": 10, "pitch": 80,
              "dist": 1500, "easing": "linear"}],
            total_dur=4.4, fps=60, beat_period=0.3)
        pitches = [k["pitch"] for k in keys]
        self.assertGreaterEqual(min(pitches), 25.0)
        self.assertLessEqual(max(pitches), 65.0)

    def test_build_sequence_low_pitch_height(self):
        shot = {"shot_id": "s", "start": 0.0, "end": 4.4,
                "camera": {"scene_keyframes": [
                    {"t": 0.0, "yaw": 0.0, "pitch": 26.0,
                     "dist": 1400.0},
                    {"t": 4.4, "yaw": 5.0, "pitch": 26.0,
                     "dist": 1400.0}]}}
        seq = replay_film.build_sequence(shot, (0.0, 0.0, 0.0))
        ys = [p["value"]["y"] for p in seq["cameraPosition"]]
        # pitch 26 at dist 1400 -> height ~614, above the 401 floor
        self.assertTrue(all(400.0 < y < 700.0 for y in ys))
        rots = [r["value"]["y"] for r in seq["cameraRotation"]]
        self.assertTrue(all(25.0 <= r <= 65.0 for r in rots))


class DurationIntegrityTest(unittest.TestCase):
    def _make_clip(self, path, video_dur, total_dur):
        subprocess.run(
            [one_click.FFMPEG, "-y", "-v", "error",
             "-f", "lavfi", "-i",
             f"testsrc2=s=320x180:r=60:d={video_dur}",
             "-f", "lavfi", "-i",
             "anullsrc=channel_layout=stereo:sample_rate=48000",
             "-t", str(total_dur),
             "-c:v", "libx264", "-crf", "12", "-preset", "fast",
             "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
            check=True, capture_output=True, timeout=120)

    def test_probe_video_duration_vs_format(self):
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "c.mp4"
            self._make_clip(clip, 3.8, 5.13)
            info = one_click._probe_video_info(clip)
            self.assertAlmostEqual(info["video_duration"], 3.8,
                                   delta=0.05)
            self.assertAlmostEqual(info["duration"], 5.13,
                                   delta=0.05)

    def test_xfade_join_matches_declared_durations(self):
        # montage_12 shape: video shorter than declared duration.
        with tempfile.TemporaryDirectory() as td:
            clips = []
            for i in range(4):
                clip = Path(td) / f"c{i}.mp4"
                self._make_clip(clip, 3.8, 5.13)
                clips.append((str(clip), 4.4))
            out = Path(td) / "joined.mp4"
            one_click._xfade_chain(
                clips, str(out), 0.15,
                transitions=[("fade", 0.14)] * 3)
            info = one_click._probe_video_info(out)
            expected = 4 * 4.4 - 3 * 0.14
            self.assertAlmostEqual(info["video_duration"], expected,
                                   delta=0.1)


if __name__ == "__main__":
    unittest.main()
