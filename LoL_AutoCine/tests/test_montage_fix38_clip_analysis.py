"""fix38: 19:00 clip-analysis improvements.  Synthetic data only.

1. No fade through black/white (fog dips, dissolve only).
2. Warmer grade + corner haze (fix43: one step weaker).
3. Replay-only closer take preferred, haze floored.
4. Finale linger on one take, switches pre-kill only.
5. Slow floor raised + minterpolate never duplicates.
6. -14 LUFS loudnorm on the final mix.
7. NVENC CQ24 / libx264 CRF23 (fix43, lighter files).
"""
import shutil
import subprocess
import unittest

from montage_studio import media
from montage_studio.multiangle import slice_windows
from montage_studio.presentation import (
    SLOW_MIN_SPEED, TRANSITION_CYCLE, UNIFIED_GRADE,
    build_presentation, validate_presentation)
from montage_studio.production import _replayonly_styles
from montage_studio.production_render import (
    AUDIO_TARGET_LUFS, ENCODE, ENCODE_NVENC, _loudness_filter,
    _plan_transitions, _warp_video, effect_filter)

SHOT = {"output_start": 0, "output_end": 360, "anchor_output": 240,
        "shot_id": "shot-002",
        "events": [{"role": "kill", "output_frame": 240}]}


def _pres(index=0, tier="hot"):
    return build_presentation(
        SHOT, {"tier": tier, "energy": 0.9, "index": index,
               "is_final": False, "climax_aligned": False,
               "bpm": 128}, ())


class TransitionFogTests(unittest.TestCase):
    def test_no_fadewhite_or_fadeblack(self):
        self.assertEqual(TRANSITION_CYCLE, ("fade", "dissolve"))
        for index in range(6):
            self.assertIn(_pres(index)["transition"]["name"],
                          TRANSITION_CYCLE)
        for old in ("fadewhite", "fadeblack", "circleopen"):
            out = validate_presentation(
                {"transition": {"name": old, "duration": 0.4}})
            self.assertEqual(out["transition"]["name"], "fade")

    def test_old_plan_transition_sanitised_at_assemble(self):
        plan = {"shots": [
                    {"output_start": 0, "output_end": 360,
                     "anchor_output": 240},
                    {"output_start": 360, "output_end": 720,
                     "anchor_output": 600}],
                "auto_judgment": {"shots": [
                    {"presentation": {"transition": {
                        "name": "fadewhite", "duration": 0.5}}},
                    {"presentation": {}}]}}
        # fix45: old-plan name sanitised to dissolve and the
        # duration capped at TRANSITION_MAX_SECONDS (0.30).
        self.assertEqual(_plan_transitions(plan),
                         [("dissolve", 0.3)])

    def test_edge_dips_and_finale_are_fog_not_black(self):
        style = {"style": "cinematic", "grade": 0.28,
                 "accent": 0.0, "effects": {"glint": 0.2},
                 "presentation": _pres()}
        vf = effect_filter(style, SHOT, size=(640, 360))
        self.assertNotIn("fade=t=in", vf)
        self.assertNotIn("fade=t=out", vf)
        self.assertIn("eq=brightness='min(-0.16*", vf)
        finale = dict(SHOT, finale_tail=True)
        vf = effect_filter(style, finale, size=(640, 360))
        self.assertNotIn("fade=t=out", vf)
        self.assertIn("eq=brightness='-0.16*clip(", vf)
        self.assertIn("color=0x4a3b2e", vf)
        self.assertNotIn("color=black:t=fill[finblack]", vf)


class WarmGradeHazeTests(unittest.TestCase):
    def test_warm_balance_recorded_and_rendered(self):
        self.assertEqual(UNIFIED_GRADE["balance"],
                         (0.10, 0.015, -0.12))
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": _pres()}, SHOT, size=(640, 360))
        self.assertIn("colorbalance=rs=0.08:gs=0.015:bs=-0.10"
                      ":rm=0.10:gm=0.015:bm=-0.12", vf)

    def test_haze_present_one_step_weaker(self):
        pres = _pres()
        self.assertEqual(pres["glow"]["haze"], 0.17)
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": pres}, SHOT, size=(640, 360))
        # angle 0.32 * 0.17 / 0.14 = 0.389 (fix43, was 0.526).
        self.assertIn("vignette=angle=0.389:mode=backward", vf)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_synthetic_frame_warm_and_corners_bright(self):
        # Cold flat frame R/B=0.82 (the 19:00 measurement).
        w, h = 320, 180
        frame = bytes([82, 95, 100]) * (w * h)
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": _pres()}, SHOT, size=(w, h))
        out = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-i", "-",
             "-vf", vf, "-frames:v", "1", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-"], input=frame)
        px = [out[i:i + 3] for i in range(0, len(out), 3)]

        def mean(region):
            return [sum(p[c] for p in region) / len(region)
                    for c in range(3)]
        centre = mean([px[y * w + x]
                       for y in range(h // 2 - 10, h // 2 + 10)
                       for x in range(w // 2 - 10, w // 2 + 10)])
        corners = mean([px[y * w + x]
                        for y in list(range(20)) + list(range(h - 20, h))
                        for x in list(range(20)) + list(range(w - 20, w))])
        self.assertGreater(centre[0] / centre[2], 1.05)
        self.assertGreater(sum(corners) / sum(centre), 1.1)


class ReplayOnlyCloserTests(unittest.TestCase):
    def test_replayonly_haze_floored(self):
        styles = _replayonly_styles(
            {"shot-001": {"style": "cinematic", "grade": 0.28,
                          "accent": 0.0, "presentation": {}}})
        glow = styles["shot-001"]["presentation"]["glow"]
        self.assertGreaterEqual(glow["haze"], 0.17)


class FinaleLingerTests(unittest.TestCase):
    def test_finale_linger_one_take(self):
        windows = slice_windows(9.0, [4.5], 6, finale=True)
        # Switches only before kill-1.2; from there one window
        # on the normal take to the end.
        self.assertEqual(windows[-1],
                         {"start": 3.3, "end": 9.0, "angle": 0})
        self.assertTrue(all(w["end"] <= 3.3 or w["angle"] == 0
                            for w in windows))
        self.assertTrue(any(w["angle"] > 0 for w in windows))
        # Tiling exact, no repeated instant.
        self.assertEqual(windows[0]["start"], 0.0)
        for prev, nxt in zip(windows, windows[1:]):
            self.assertEqual(prev["end"], nxt["start"])

    def test_non_finale_unchanged_shape(self):
        windows = slice_windows(9.0, [4.5], 6)
        self.assertTrue(any(w["angle"] > 0 and w["start"] > 5.1
                            for w in windows))


class SlowDuplicateTests(unittest.TestCase):
    def test_slow_floor_raised(self):
        self.assertEqual(SLOW_MIN_SPEED,
                         {"medium": 0.55, "hot": 0.45,
                          "finale": 0.40})

    def test_minterpolate_never_duplicates(self):
        graph = _warp_video("rawv", [[0, 0], [120, 60], [240, 240]],
                            "v", interpolate=True)
        self.assertIn("minterpolate=fps=60:mi_mode=blend:scd=none",
                      graph)


class LoudnessTests(unittest.TestCase):
    def test_minus14_lufs(self):
        self.assertEqual(AUDIO_TARGET_LUFS, -14.0)
        self.assertIn("loudnorm=I=-14:TP=-1.0", _loudness_filter())


class LighterEncodeTests(unittest.TestCase):
    def test_cq24_and_crf23(self):
        self.assertIn("24", ENCODE_NVENC)
        self.assertIn("22M", ENCODE_NVENC)
        self.assertNotIn("18", ENCODE_NVENC)
        self.assertEqual(ENCODE[ENCODE.index("-crf") + 1], "23")
        names = [name for name, _head in media.NVENC_PROFILES]
        self.assertEqual(names[0], "p5_hq_vbr_cq24")
        for name, head in media.NVENC_PROFILES:
            self.assertNotIn("18", head, name)
            self.assertNotIn("19", head, name)
            self.assertNotIn("21", head, name)


if __name__ == "__main__":
    unittest.main()
