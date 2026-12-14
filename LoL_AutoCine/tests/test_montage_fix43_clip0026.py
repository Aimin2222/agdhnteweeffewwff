"""fix43: 0026 clip-analysis improvements.  Synthetic data only.

1. Closer camera (normal 1080 / replay-only 900) + KILL 6%.
2. Haze/glow/fog one step weaker, grade less warm/bright.
3. Shot length 3.5-6.5s by importance/energy (not uniform 4.7s).
4. Warp-piece overlap: no near-duplicate pairs at breakpoints.
5. Finale stronger smoothing, mist fade capped (-0.28 in fix43, -0.16 since fix45).
6. Low angles raised (>=24deg), nearClip repair 90.
7. Loudness measured + linear correction to -14 LUFS.
8. NVENC CQ18 + 50M cap / libx264 CRF16.
9. HP bars default OFF.
"""
import inspect
import os
import shutil
import subprocess
import tempfile
import unittest

from montage_studio import media
from montage_studio.live_capture import capture_shots
from montage_studio.multiangle import extra_angles, slice_windows
from montage_studio.planner import (
    Preferences, importance_lengths, target_shot_seconds)
from montage_studio.presentation import (
    UNIFIED_GRADE, build_presentation, speed_breakpoints)
from montage_studio.production import _replayonly_styles
from montage_studio.production_render import (
    ENCODE, ENCODE_NVENC, _warp_video, ass_callout_document,
    effect_filter)
from montage_studio.render_fx import (
    FINALE_FX, MODEST_FX, NEAR_CLIP_MODEST, modest_fx_values)
from montage_studio.sequence_capture import (
    CAMERA_CURVE_PRESETS, FINALE_SMOOTH_SIGMA_SECONDS)

SHOT = {"output_start": 0, "output_end": 360, "anchor_output": 240,
        "shot_id": "shot-002",
        "events": [{"role": "kill", "output_frame": 240}]}


def _pres():
    return build_presentation(
        SHOT, {"tier": "hot", "energy": 0.9, "index": 0,
               "is_final": False, "climax_aligned": False,
               "bpm": 128}, ())


class CloserCameraCalloutTests(unittest.TestCase):
    def test_callout_bottom_centre_fix56(self):
        doc = ass_callout_document("KILL", SHOT, (1920, 1080))
        self.assertIn(",73,", doc)  # fix56: 1080 * 0.068 = 73
        self.assertIn("\\an2\\pos(960,1026)", doc)
        # fix59: presentation never carries a kill callout
        # (abolished); the manual drawtext path stays at the
        # base 73px with no presentation scale.
        self.assertNotIn("callout", _pres())
        style = {"style": "cinematic", "grade": 0.28, "accent": 0.0,
                 "callout": True, "presentation": _pres()}
        vf = effect_filter(style, SHOT, fontfile="/tmp/font.ttf",
                           size=(1920, 1080), ass_path="")
        self.assertIn("fontsize=73", vf)  # fix59: no callout scale

    def test_low_angles_raised(self):
        angles = {a["key"]: a for a in extra_angles(
            "lolnam_cinema", limit=12, is_finale=True)}
        for key in ("low", "rise", "fall", "spiral"):
            params = angles[key]["params"]
            for field in ("elev_start", "elev_end", "third_elev"):
                if field in params:
                    self.assertGreaterEqual(params[field], 24.0,
                                            (key, field))
        self.assertEqual(angles["low"]["params"]["third_dist"], 800.0)
        self.assertEqual(angles["side_lr"]["params"]["third_dist"],
                         1050.0)


class WeakerHazeTests(unittest.TestCase):
    def test_glow_haze_grade_weaker(self):
        pres = _pres()
        self.assertEqual(pres["glow"]["haze"], 0.15)
        self.assertEqual(pres["glow"]["base"], 0.05)
        self.assertEqual(UNIFIED_GRADE["balance"],
                         (0.10, -0.015, -0.12))  # fix56 warmer
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": pres}, SHOT, size=(640, 360))
        self.assertIn("colorbalance=rs=0.03:gs=-0.01:bs=-0.04"
                      ":rm=0.10:gm=-0.015:bm=-0.12", vf)
        self.assertIn("brightness=0.015", vf)  # fix56 lift

    def test_replayonly_haze_cut_fix46(self):
        styles = _replayonly_styles({"shot-001": {}})
        glow = styles["shot-001"]["presentation"]["glow"]
        self.assertEqual(glow["haze"], 0.15)
        self.assertEqual(glow["base"], 0.05)  # fix53b replayonly floor

    def test_fog_weaker_and_near_clip(self):
        self.assertEqual(MODEST_FX["depthFogIntensity"], 0.08)
        self.assertEqual(MODEST_FX["heightFogIntensity"], 0.0)
        self.assertFalse(MODEST_FX["heightFogEnabled"])
        self.assertEqual(FINALE_FX["depthFogIntensity"], 0.12)
        self.assertEqual(NEAR_CLIP_MODEST, 300.0)  # fix59 object-erase
        values = modest_fx_values({"nearClip": 10.0})
        self.assertEqual(values["nearClip"], 300.0)  # fix59


class ShotLengthTests(unittest.TestCase):
    def test_target_range_by_importance(self):
        # fix63 standard lengths: assist ~2.16s, single kill
        # 1.5+1.2=2.7s nominal, multi-kill nominal only (the
        # chained span + standard rolls decide the real cut).
        self.assertLessEqual(target_shot_seconds(["assist"], 0.5, 0),
                             2.3)
        single_low = target_shot_seconds(["kill"], 0.0, 1)
        single_high = target_shot_seconds(["kill"], 1.0, 1)
        self.assertLess(single_low, single_high)
        self.assertGreaterEqual(
            target_shot_seconds(["kill", "kill"], 0.5, 1), 4.2)
        self.assertGreaterEqual(
            target_shot_seconds(["kill"] * 3, 0.5, 1), 5.4)
        for roles in (["kill"], ["kill", "kill"], ["assist"]):
            for index in range(8):
                value = target_shot_seconds(roles, 0.5, index)
                self.assertTrue(2.0 <= value <= 5.5, value)

    def test_importance_caps_span_range(self):
        pref = Preferences()
        # fix63: standard 1.5/1.2 scaled by importance
        # (assist x0.8, triple kill x1.25).
        pre, post = importance_lengths(["assist"], pref)
        self.assertAlmostEqual(pre, 1.2)
        self.assertAlmostEqual(post, 0.96)
        self.assertEqual(importance_lengths(["kill"], pref),
                         (1.5, 1.2))
        pre, post = importance_lengths(["kill"] * 3, pref)
        self.assertAlmostEqual(pre + post, 3.375)


class WarpOverlapTests(unittest.TestCase):
    def test_warp_graph_overlaps_pieces(self):
        graph = _warp_video(
            "raw", [[0, 0], [12, 10], [24, 21], [36, 36]], "v")
        # Interior piece borrows 3 source frames each side and
        # trims the retimed lead-in away.
        self.assertIn("trim=start_frame=7:end_frame=24", graph)
        self.assertIn("trim=start_frame=3:end_frame=15", graph)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_no_duplicate_pairs_at_breakpoints(self):
        import numpy as np
        points = speed_breakpoints(288, 240, 1.0, min_speed=0.45)
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src.mp4")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                 "testsrc2=size=320x180:rate=60:duration=4.8",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", src],
                check=True)
            graph = ("[0:v]trim=end_frame=288,"
                     "setpts=PTS-STARTPTS[raw];"
                     + _warp_video("raw", points, "v")
                     + "[v]scale=160:90,format=gray[out]")
            proc = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", src,
                 "-filter_complex", graph, "-map", "[out]",
                 "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
        frames = np.frombuffer(proc.stdout, dtype=np.uint8)
        count = len(frames) // (160 * 90)
        frames = frames[:count * 160 * 90].reshape(count, -1)
        diffs = np.abs(np.diff(frames.astype(np.int16), axis=0)
                       ).mean(axis=1)
        self.assertEqual(count, 288)
        # fix56 landing hit-stop intentionally holds near-
        # duplicate frames around the kill (frame 240); outside
        # that window the warp overlap must still prevent
        # duplicate pairs at breakpoints.
        outside = [d for i, d in enumerate(diffs)
                   if not 228 <= i <= 264]
        self.assertLess(float((np.array(outside) < 0.5).mean()),
                        0.02)
        self.assertLess(float((diffs < 0.5).mean()), 0.05)


class FinaleTests(unittest.TestCase):
    def test_finale_smoothing_stronger(self):
        # fix61 stronger finale smoothing; fix63 presets are
        # smoothing-only (no dist_end pull-back multiplier).
        self.assertEqual(FINALE_SMOOTH_SIGMA_SECONDS, 0.35)
        linger = CAMERA_CURVE_PRESETS["linger"]
        self.assertEqual(linger["position_sigma"], 0.09)
        self.assertNotIn("dist_end", linger)

    def test_finale_window_protected_from_kill_minus_1_2(self):
        windows = slice_windows(8.0, [4.0], 3, finale=True)
        protected = [w for w in windows if w["angle"] == 0]
        self.assertTrue(any(w["start"] <= 2.8 and w["end"] == 8.0
                            for w in protected))

    def test_mist_fade_capped(self):
        style = {"style": "cinematic", "grade": 0.28, "accent": 0.0,
                 "effects": {"glint": 0.2}, "presentation": _pres()}
        finale = dict(SHOT, finale_tail=True)
        vf = effect_filter(style, finale, size=(640, 360))
        self.assertIn("eq=brightness='-0.12*clip(", vf)  # fix56 fade cap
        self.assertIn("color=0x3a3a42", vf)  # fix56 lighter fog pad
        vf = effect_filter(style, dict(SHOT, shot_id="shot-002"),
                           size=(640, 360))
        self.assertIn("-0.16*", vf)


class LoudnessTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_measure_and_correct_to_minus14(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "candidate.mp4")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                 "color=s=320x180:r=30:d=6", "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=48000:duration=6",
                 "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-af", "volume=12dB",
                 "-c:a", "aac", "-shortest", path], check=True)
            before = media.measure_loudness_lufs(path, "ffmpeg")
            self.assertIsNotNone(before)
            qa = media.correct_loudness(path, "ffmpeg")
            after = media.measure_loudness_lufs(path, "ffmpeg")
            self.assertIsNotNone(after)
            self.assertLessEqual(abs(after - (-14.0)), 0.6,
                                 (before, qa, after))


class EncodeAndHpTests(unittest.TestCase):
    def test_cq18_crf16(self):
        self.assertIn("18", ENCODE_NVENC)
        self.assertIn("50M", ENCODE_NVENC)
        self.assertEqual(ENCODE[ENCODE.index("-crf") + 1], "16")
        names = [name for name, _head in media.NVENC_PROFILES]
        self.assertIn("p5_hq_vbr_cq18", names)
        self.assertTrue(any("cq19" in n for n in names))  # fallback rung

    def test_hp_bars_default_off(self):
        default = inspect.signature(
            capture_shots).parameters["hp_bars"].default
        self.assertIs(default, False)


if __name__ == "__main__":
    unittest.main()
