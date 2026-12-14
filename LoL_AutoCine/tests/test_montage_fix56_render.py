"""fix56 rendering: highlight 3D-main, recording crop, finale
afterglow, centred KILL label, warm grade with green/yellow
separation, landing slow/hit-stop/shake, music 音抜き, accent
rotation, quality-gate diagnostics (0153 harsh reviews +
perfect-10 proposals).  Synthetic only."""
import colorsys
import shutil
import subprocess
import unittest

from montage_studio import production_render as pr
from montage_studio.presentation import (
    UNIFIED_GRADE, _select_accents, speed_breakpoints)

FFMPEG = shutil.which("ffmpeg")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _shot(n=216, at=120, **kw):
    shot = {"shot_id": "shot-001", "output_start": 0,
            "output_end": n, "anchor_output": at,
            "events": [{"output_frame": at, "role": "kill"}]}
    shot.update(kw)
    return shot


def _share(shot):
    n = shot["output_end"] - shot["output_start"]
    return sum(b - a for a, b in pr.cutaway_ranges(shot)) / n


class HighlightCutawayTests(unittest.TestCase):
    def test_normal_shot_unchanged_accent_balance(self):
        shot = _shot()
        self.assertFalse(pr.is_highlight_shot(shot))
        self.assertEqual(pr.protected_ranges(shot), [(48, 204)])
        self.assertEqual(pr.cutaway_ranges(shot), [(0, 48)])
        self.assertLessEqual(_share(shot), 0.30)

    def test_long_normal_shot_still_capped(self):
        shot = _shot(n=600, at=300)
        self.assertLessEqual(_share(shot), 0.32)

    def test_finale_3d_is_main_footage(self):
        shot = _shot(n=330, at=240, finale_tail=True)
        self.assertTrue(pr.is_highlight_shot(shot))
        self.assertEqual(pr.protected_ranges(shot), [(210, 276)])
        self.assertGreater(_share(shot), 0.50)

    def test_multi_kill_highlight_3d_is_main(self):
        shot = _shot(n=390, at=300)
        shot["events"] = [{"output_frame": 180, "role": "kill"},
                          {"output_frame": 300, "role": "kill"}]
        self.assertTrue(pr.is_highlight_shot(shot))
        self.assertGreater(_share(shot), 0.50)

    def test_climax_aligned_is_highlight(self):
        self.assertTrue(pr.is_highlight_shot(
            _shot(climax_aligned=True)))


class RecordingCropTests(unittest.TestCase):
    def test_crop_zoom_capped_and_centred_above_middle(self):
        self.assertLessEqual(pr.RECORDING_CROP_ZOOM,
                             pr.RECORDING_CROP_MAX_ZOOM)
        self.assertLessEqual(pr.RECORDING_CROP_MAX_ZOOM, 1.50)
        chain = pr.recording_crop_filter(_shot(), (1920, 1080))
        self.assertIn("crop=w='trunc(iw*0.7042/2)*2'", chain)
        self.assertIn("scale=1920:1080", chain)
        # Crop window bottom leaves the HUD bar outside: the
        # window ends at ~76% of frame height.
        frac = 1.0 / pr.RECORDING_CROP_ZOOM
        cy = pr.RECORDING_CROP_CENTER[1]
        self.assertLess(cy + frac / 2, 0.80)

    def test_subject_center_honoured_and_clamped(self):
        shot = _shot(subject_center=[0.0, 1.0])
        chain = pr.recording_crop_filter(shot, (1920, 1080))
        self.assertIn("(iw-ow)*0.0000", chain)
        self.assertIn("(ih-oh)*1.0000", chain)

    def test_vertical_not_double_cropped(self):
        self.assertEqual(
            pr.recording_crop_filter(_shot(), (1080, 1920), "9:16"),
            "")


class FinaleAfterglowTests(unittest.TestCase):
    def test_fade_starts_after_afterglow(self):
        shot = _shot(n=330, at=240, finale_tail=True)
        start, fade = pr._finale_fade_window(shot, 330)
        self.assertGreaterEqual((start - 240) / 60, 0.40)
        self.assertEqual(start + fade, 330)
        plan = {"duration_frames": 330, "shots": [shot]}
        self.assertAlmostEqual(pr._finale_audio_fade_seconds(plan),
                               fade / 60, places=3)

    def test_effect_filter_fade_window_and_depth(self):
        shot = _shot(n=330, at=240, finale_tail=True)
        vf = pr.effect_filter(
            {"style": "clean", "grade": 0., "accent": 0.}, shot)
        self.assertIn("-0.12*clip((t-4.4000)/1.1000,0,1)", vf)

    def test_long_finale_keeps_full_fade(self):
        shot = _shot(n=600, at=240, finale_tail=True)
        start, fade = pr._finale_fade_window(shot, 600)
        self.assertEqual((start, fade), (528, 72))


class CalloutTests(unittest.TestCase):
    def test_ass_bottom_centre(self):
        doc = pr.ass_callout_document("KILL", _shot(), (1920, 1080))
        self.assertIn("\\an2\\pos(960,1026)", doc)
        self.assertNotIn("\\an1", doc)

    def test_drawtext_bottom_centre(self):
        vf = pr.effect_filter(
            {"style": "clean", "grade": 0., "accent": 0.,
             "callout": True}, _shot(), fontfile=FONT)
        self.assertIn("x=(w-tw)/2:y=h-th-54", vf)
        self.assertNotIn("x=48", vf)


class GradeTests(unittest.TestCase):
    def test_unified_grade_values(self):
        self.assertEqual(UNIFIED_GRADE["saturation"], 0.84)
        self.assertEqual(UNIFIED_GRADE["contrast"], 1.06)
        self.assertEqual(UNIFIED_GRADE["balance"],
                         (0.10, -0.015, -0.12))

    def test_render_chain_mirrors_grade(self):
        vf = pr.effect_filter(
            {"style": "clean", "grade": 0., "accent": 0.}, _shot())
        self.assertIn("saturation=0.84", vf)
        self.assertIn("curves=all='0/0.045", vf)
        self.assertIn("rm=0.10:gm=-0.015:bm=-0.12", vf)
        self.assertIn("huesaturation=colors=g+y", vf)
        self.assertIn("huesaturation=colors=r+m", vf)

    @unittest.skipUnless(FFMPEG, "ffmpeg required")
    def test_synthetic_colour_direction(self):
        vf = pr.effect_filter(
            {"style": "clean", "grade": 0., "accent": 0.}, _shot(),
            ffmpeg=FFMPEG)

        def pixel(color):
            out = subprocess.check_output(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 f"color=c={color}:s=64x64:d=0.1:r=10",
                 "-vf", vf + ",format=rgb24",
                 "-frames:v", "1", "-f", "rawvideo", "-"])
            return out[0], out[1], out[2]

        r, g, b = pixel("0x808080")          # neutral -> warm
        self.assertTrue(1.05 <= r / b <= 1.20, (r, g, b))
        r, g, b = pixel("0x8fa3b8")          # blue snow warms up
        self.assertGreater(r / b, 0.88)
        r, g, b = pixel("0x9aa832")          # yellow-green desat
        _, sat, _ = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        self.assertLess(sat, 0.50)
        r, g, b = pixel("0x000000")          # shadow floor lift
        self.assertGreaterEqual(0.299 * r + 0.587 * g + 0.114 * b, 8)


def _slopes(points):
    return [(b[1] - a[1]) / (b[0] - a[0])
            for a, b in zip(points, points[1:])]


def _slope_at(points, frame):
    for (a, _), slope in zip(zip(points, points[1:]),
                             _slopes(points)):
        if a[0] <= frame:
            found = slope
    return found


class LandingSlowTests(unittest.TestCase):
    def test_landing_shape(self):
        points = speed_breakpoints(510, 240, 1.0, min_speed=0.30)
        self.assertEqual(points[0], [0, 0])
        self.assertEqual(points[-1], [510, 510])
        self.assertIn([240, 240], points)
        self.assertTrue(all(b[0] > a[0] and b[1] > a[1]
                            for a, b in zip(points, points[1:])))
        # Approach already slow into the kill, hit-stop segment
        # at impact, afterglow recovering by kill+0.4s.
        self.assertLessEqual(_slope_at(points, 231), 0.45)
        self.assertLessEqual(_slope_at(points, 240), 0.35)
        self.assertTrue(0.35 <= _slope_at(points, 252) <= 0.75)

    def test_multikill_shortens_afterglow(self):
        points = speed_breakpoints(
            390, 300, 1.0, min_speed=0.45,
            neighbour_kill_gap_seconds=1.5)
        self.assertIn(300 + 11, [p[0] for p in points])

    def test_pre_kill_placement_not_landing_shaped(self):
        points = speed_breakpoints(
            510, 240, 1.0, min_speed=0.5,
            min_offset_seconds=-0.6)
        self.assertIsNotNone(points)
        self.assertIn([240, 240], points)


class LandingPresentationTests(unittest.TestCase):
    def _style(self, pres):
        return {"style": "clean", "grade": 0., "accent": 0.,
                "presentation": pres}

    def test_kill_zoom_gaussian_no_abrupt_punch(self):
        pres = {"beat_motion": {"period": 0.5, "phase": 0.0,
                                "zoom": 0.05, "shake_px": 0.0}}
        vf = pr.effect_filter(self._style(pres), _shot())
        self.assertIn("exp(-pow((t-2.0000)/0.075,2))", vf)
        self.assertNotIn("mod(t-", vf)

    def test_landing_shake_bounded_decay(self):
        pres = {"speed": {"breakpoints": [[0, 0], [216, 216]],
                          "kill_frame": 120}}
        vf = pr.effect_filter(self._style(pres), _shot())
        self.assertIn("sin(2*PI*19*(t-2.0000))*10.00", vf)
        self.assertIn("between(t,2.0000,2.1400)", vf)

    def test_no_shake_without_landing_accent(self):
        vf = pr.effect_filter(self._style({"tier": "hot"}), _shot())
        self.assertNotIn("sin(2*PI*19", vf)


class MusicDipTests(unittest.TestCase):
    def _plan(self):
        shot = _shot(n=330, at=240, finale_tail=True)
        return {"duration_frames": 330, "shots": [shot],
                "auto_judgment": {"shots": [{"presentation": {
                    "energy": 0.8,
                    "audio_events": [{"time": 4.0, "stop": True,
                                      "depth": 0.35,
                                      "sfx_volume": 0.0}]}}]}}

    def test_landing_dip_and_lowpass(self):
        plan = self._plan()
        expr, sfx = pr._music_presentation(plan)
        self.assertIn("between(t,3.8500,4.0000)", expr)
        self.assertIn("1-0.55*sin(PI*(t-3.8500)/0.15)", expr)
        self.assertEqual(sfx, [])  # kill SFX stays banned
        self.assertEqual(
            pr._music_lowpass_dip_filter(plan),
            ",lowpass=f=800:enable='between(t,3.8500,4.0000)'")

    def test_manual_plan_no_dip(self):
        plan = {"duration_frames": 216, "shots": [_shot()]}
        self.assertEqual(pr._music_presentation(plan), (None, []))
        self.assertEqual(pr._music_lowpass_dip_filter(plan), "")


class AccentRotationTests(unittest.TestCase):
    def _pres(self):
        return {"speed": {},
                "slow_judgment": {"score": 0, "codes": ["tier_hot"]},
                "beat_motion": {},
                "glow": {"kill_boost": 0.0}}

    def test_preferred_hero_rotates_by_index(self):
        row0 = {"index": 0}
        chosen0 = _select_accents(
            self._pres(), row0, tier="hot", energy=0.5,
            highlight=False, kill_count=1)["selection"]["chosen"]
        row1 = {"index": 1}
        chosen1 = _select_accents(
            self._pres(), row1, tier="hot", energy=0.5,
            highlight=False, kill_count=1)["selection"]["chosen"]
        self.assertEqual(chosen0, ["slow"])
        self.assertEqual(chosen1, ["zoom"])


class QualityGateTests(unittest.TestCase):
    def test_gate_records_and_judges_measured_only(self):
        shot = _shot(n=330, at=240, finale_tail=True)
        plan = {"duration_frames": 330, "shots": [shot]}
        gate = pr._quality_gate(plan, {"loudness_lufs": -14.0})
        self.assertTrue(gate["passed"])
        self.assertFalse(gate["complete"])
        self.assertIn("duplicate_frame_ratio",
                      gate["not_measured"])
        self.assertEqual(
            gate["diagnostics"]["targets"]
            ["duplicate_frame_ratio_max"], 0.005)
        self.assertEqual(
            gate["diagnostics"]["finale_afterglow_seconds"], 0.4)

    def test_gate_fails_loudness_out_of_range(self):
        plan = {"duration_frames": 216, "shots": [_shot()]}
        gate = pr._quality_gate(plan, {"loudness_lufs": -20.0})
        self.assertFalse(gate["passed"])


if __name__ == "__main__":
    unittest.main()
