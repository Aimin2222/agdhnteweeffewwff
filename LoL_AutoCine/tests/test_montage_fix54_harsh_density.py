"""fix54: other-AI harsh-review remainder.

Gemini/ChatGPT/Genspark/Claude on the 2113 cut: ~85% wasted
length, subject ~10% of frame height at the kill, rock/terrain
occlusion, kill moment the quietest part, flat grey colour.
"""
import colorsys
import shutil
import subprocess
import unittest

from montage_studio.planner import (
    FINALE_POST_SECONDS, Preferences, importance_lengths,
    target_shot_seconds)
from montage_studio.presentation import (
    UNIFIED_GRADE, build_presentation, validate_presentation)
from montage_studio.production_render import (
    ass_callout_document, effect_filter)
from montage_studio.camera_solver import kill_weight, solve_camera

SHOT = {"shot_id": "shot-001", "source_start": 0,
        "source_end": 300, "output_start": 0, "output_end": 300,
        "anchor_event": "1", "anchor_output": 180,
        "events": [{"id": "1", "role": "kill", "match_time": 10.0,
                    "source_frame": 180, "output_frame": 180}],
        "camera": {"scene_keyframes": []}, "grade": 0.28,
        "climax_aligned": False}
STYLE = {"style": "cinematic", "grade": 0.38, "accent": 0.34}


def _pres(tier="hot", bpm=150, **row):
    base = {"tier": tier, "energy": 0.8, "index": 0, "bpm": bpm}
    base.update(row)
    beats = list(range(0, 600, 24))  # 150 BPM
    return build_presentation(dict(SHOT), base, beats)


class DensityTests(unittest.TestCase):
    def test_finale_ends_soon_after_last_kill(self):
        self.assertLessEqual(FINALE_POST_SECONDS, 1.5)
        _pre, post = importance_lengths(
            ["kill"], Preferences(), is_finale=True)
        self.assertLessEqual(post, 1.5)

    def test_shots_tighter_around_kill(self):
        self.assertLess(Preferences().pre, 5.0)
        self.assertLess(target_shot_seconds(["kill"], 0.5, 0), 5.0)
        self.assertLess(
            target_shot_seconds(["kill"], is_finale=True), 6.5)
        self.assertLess(
            target_shot_seconds(["kill", "kill"], 0.5, 1), 7.0)
        # Importance ordering kept: multi > single > assist.
        self.assertGreater(
            target_shot_seconds(["kill", "kill"], 0.5, 1),
            target_shot_seconds(["kill"], 0.5, 1))
        self.assertGreater(
            target_shot_seconds(["kill"], 0.5, 1),
            target_shot_seconds(["assist"], 0.5, 1))


class CameraPushInTests(unittest.TestCase):
    def test_push_in_only_around_kill(self):
        # fix63: the kill push-in factor helpers were deleted
        # (multiplier consolidation); the push-in is now the
        # solver occupancy band itself, driven by kill_weight
        # (normal 8-14% -> kill 12-20%), smooth at the edges.
        self.assertEqual(kill_weight(5.0, [10.0]), 0.0)
        self.assertEqual(kill_weight(10.0, [10.0]), 1.0)
        self.assertEqual(kill_weight(12.0, [10.0]), 0.0)
        weights = [kill_weight(8.0 + 0.1 * i, [10.0])
                   for i in range(50)]
        steps = [abs(b - a) for a, b in zip(weights, weights[1:])]
        self.assertLess(max(steps), 0.35)
        # A too-close desired offset is held at the normal
        # band top in travel and allowed closer (but never
        # under the 800 kill floor) across the kill.
        n = 241
        times = [i / 60.0 for i in range(n)]
        targets = [(0.0, 0.0, 0.0)] * n
        offsets = [(0.0, 283.0, -283.0)] * n  # distance ~400
        _o, _r, rows, _d = solve_camera(
            times, targets, list(targets), offsets,
            [60.0] * n, kill_times=[2.0], yaw_offset_deg=0.0)
        travel = rows[0]["distance"]
        kill = min(rows, key=lambda r: abs(r["time"] - 2.0))
        self.assertLess(kill["distance"], travel)
        self.assertGreaterEqual(kill["distance"], 800.0)
        self.assertLessEqual(kill["occupancy"], 0.20 + 0.001)


class KillLandingTests(unittest.TestCase):
    def test_every_kill_shot_has_landing_accent(self):
        for tier, bpm in (("hot", 150), ("medium", 120),
                          ("quiet", 90)):
            pres = _pres(tier=tier, bpm=bpm)
            chosen = pres["selection"]["chosen"]
            self.assertTrue(
                {"slow", "zoom"} & set(chosen)
                or "beat_motion" in pres
                or "speed" in pres,
                (tier, chosen))
            self.assertNotIn("callout", pres)  # fix59 abolished
            self.assertGreater(pres["glow"]["kill_boost"], 0.0)

    def test_zoom_peak_on_kill_frame(self):
        pres = _pres(tier="hot", bpm=150)
        if "beat_motion" in pres:
            beat = pres["beat_motion"]
            period = beat["period"]
            kill_t = SHOT["anchor_output"] / 60
            offset = abs((kill_t - beat["phase"]) % period)
            offset = min(offset, period - offset)
            self.assertLess(offset, 1 / 60 + 1e-6)
            self.assertGreater(beat["zoom"], 0.035)
            self.assertLessEqual(beat["zoom"], 0.05)

    def test_validator_zoom_cap_raised(self):
        out = validate_presentation({"beat_motion": {
            "period": 0.4, "phase": 0.0, "zoom": 0.07,
            "shake_px": 3.0}})
        self.assertEqual(out["beat_motion"]["zoom"], 0.05)
        self.assertEqual(out["beat_motion"]["shake_px"], 0.0)

    def test_callout_bigger_bold_outline(self):
        doc = ass_callout_document("KILL", SHOT, (1920, 1080),
                                   scale=1.0)
        self.assertIn(",73,", doc)  # fix56: 6.8% of 1080, centred
        self.assertIn("\\an2\\pos(960,1026)", doc)
        self.assertIn(",1,4,2,2,", doc)  # border/outline/shadow/centre-align
        pres = _pres()
        # fix59: kill text abolished; presentation has none.
        self.assertNotIn("callout", pres)


class ColourTests(unittest.TestCase):
    def test_grade_values(self):
        # fix56 grade: saturation down, contrast up, warmer
        # balance, lifted shadow floor (0153 blue-grey fix).
        self.assertEqual(UNIFIED_GRADE["saturation"], 0.84)
        self.assertEqual(UNIFIED_GRADE["contrast"], 1.06)
        self.assertEqual(UNIFIED_GRADE["balance"],
                         (0.10, -0.015, -0.12))
        vf = effect_filter(dict(STYLE), dict(SHOT))
        self.assertIn("saturation=0.84", vf)
        self.assertIn(
            "curves=all='0/0.045 0.25/0.255 0.5/0.53 "
            "0.75/0.785 1/0.99'", vf)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_measured_synthetic_frame(self):
        # Grey-green terrain-like frame through the real chain:
        # R/B must stay near the fix53 target (no orange
        # overshoot) while saturation rises vs the 0.80 grade.
        vf = effect_filter(dict(STYLE), dict(SHOT))
        # Strip glow split/blend graph: keep the grade head.
        grade = vf.split(",vignette")[0]
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "color=c=0x707a6a:s=64x64:d=0.1:r=60",
             "-vf", grade + ",format=rgb24",
             "-frames:v", "1", "-f", "rawvideo", "-"],
            capture_output=True, check=True).stdout
        n = len(out) // 3
        r = sum(out[0::3]) / n / 255
        g = sum(out[1::3]) / n / 255
        b = sum(out[2::3]) / n / 255
        _h, sat, _v = colorsys.rgb_to_hsv(r, g, b)
        self.assertGreater(r / b, 1.0)
        self.assertLess(r / b, 1.22)
        self.assertGreater(sat, 0.10)


if __name__ == "__main__":
    unittest.main()
