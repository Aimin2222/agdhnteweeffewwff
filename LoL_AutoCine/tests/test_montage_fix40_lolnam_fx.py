"""fix40: lolnam-analysis proposals.

- FOV interpolation (fix63: linear quasi-dense keys, FOV 55-60).
- Fog/DOF/sun keyframes + per-take finale state.
- Modest sun direction by default, restore on failure/end.
- warm/greencut/sun self-made LUT preset generation.
Synthetic data only.
"""
import tempfile
import unittest
from pathlib import Path

from montage_studio import production_render, render_fx
from montage_studio.sequence_capture import build_sequence_keyframes


class FakePlan:
    def offset_at(self, t):
        return (10.0, 20.0, 30.0)

    def rotation_at(self, t):
        return {"x": 1.0, "y": 2.0, "z": 0.0}

    def fov_at(self, t):
        return 50.0 + 10.0 * (t - 100.0) / 2.0


class FovInterpolationTests(unittest.TestCase):
    SAMPLES = [(100.0, (0.0, 0.0, 0.0)), (102.0, (200.0, 0.0, -100.0))]

    def test_fov_all_linear_in_55_60_band(self):
        # fix63: every channel blends linear (smoothStep eased
        # velocity to zero at each key and fought the frame
        # boundaries); plan FOV 50->60 is clamped to 55-60.
        seq = build_sequence_keyframes(
            self.SAMPLES, FakePlan(), 100.0, 102.0, step=0.1)
        for channel in ("fieldOfView", "cameraPosition",
                        "cameraRotation"):
            self.assertTrue(all(k["blend"] == "linear"
                                for k in seq[channel]), channel)
        values = [k["value"] for k in seq["fieldOfView"]]
        self.assertEqual(values, sorted(values))
        self.assertAlmostEqual(values[0], 55.0, delta=1.0)
        self.assertAlmostEqual(values[-1], 60.0, delta=1.0)


class FakeApi:
    def __init__(self, before=None, fail_after=None):
        self.state = {
            "depthFogEnabled": False, "depthFogIntensity": 0.0,
            "heightFogEnabled": False, "heightFogIntensity": 0.0,
            "depthOfFieldEnabled": False, "depthOfFieldCircle": 0.0,
            "sunDirection": {"x": 1.0, "y": 0.0, "z": 0.0},
        }
        if before:
            self.state.update(before)
        self.writes = []
        self.fail_after = fail_after

    def render(self):
        return dict(self.state)

    def set_render(self, **values):
        if self.fail_after is not None \
                and len(self.writes) >= self.fail_after:
            raise RuntimeError("write failed")
        self.writes.append(dict(values))
        self.state.update(values)


class SunAndKeyframeTests(unittest.TestCase):
    def setUp(self):
        render_fx.clear_pending_restore()

    def tearDown(self):
        render_fx.clear_pending_restore()

    def test_sun_nudged_by_default_and_restored(self):
        api = FakeApi()
        session = render_fx.RenderFxSession(api).apply()
        sun = session.applied["sunDirection"]
        # Leaned toward modest direction, magnitude preserved.
        self.assertLess(sun["x"], 1.0)
        self.assertGreater(sun["y"], 0.0)
        magnitude = sum(v * v for v in sun.values()) ** 0.5
        self.assertAlmostEqual(magnitude, 1.0, places=6)
        session.restore()
        self.assertEqual(api.state["sunDirection"],
                         {"x": 1.0, "y": 0.0, "z": 0.0})

    def test_sun_absent_or_zero_not_sent(self):
        values = render_fx.modest_fx_values(
            {"depthFogEnabled": False})
        self.assertNotIn("sunDirection", values)
        values = render_fx.modest_fx_values(
            {"depthFogEnabled": False,
             "sunDirection": {"x": 0, "y": 0, "z": 0}})
        self.assertNotIn("sunDirection", values)

    def test_extra_sun_wins_over_default(self):
        values = render_fx.modest_fx_values(
            {"sunDirection": {"x": 1, "y": 0, "z": 0}},
            extra={"sunDirection": {"x": 0, "y": 1, "z": 0}})
        self.assertEqual(values["sunDirection"],
                         {"x": 0, "y": 1, "z": 0})

    def test_fx_keyframes_finale_eases_denser(self):
        normal = render_fx.fx_keyframes(10.0, 20.0)
        self.assertEqual(
            [k["value"] for k in normal["depthFogIntensity"]],
            [0.08, 0.08])
        finale = render_fx.fx_keyframes(10.0, 20.0, finale=True)
        fog = finale["depthFogIntensity"]
        self.assertEqual([k["time"] for k in fog], [10.0, 16.0, 20.0])
        self.assertEqual(fog[-1]["value"], 0.12)
        self.assertTrue(all(k["blend"] == "smoothStep"
                            for ch in finale.values() for k in ch))
        with self.assertRaises(ValueError):
            render_fx.fx_keyframes(20.0, 10.0)

    def test_apply_take_finale_and_back(self):
        api = FakeApi()
        session = render_fx.RenderFxSession(api).apply()
        self.assertTrue(session.apply_take(finale=True))
        self.assertEqual(api.state["depthFogIntensity"], 0.12)
        writes = len(api.writes)
        self.assertTrue(session.apply_take(finale=True))
        self.assertEqual(len(api.writes), writes)  # no redundant write
        self.assertTrue(session.apply_take(finale=False))
        self.assertEqual(api.state["depthFogIntensity"], 0.08)
        session.restore()
        self.assertEqual(api.state["depthFogIntensity"], 0.0)

    def test_apply_take_failure_disables_updates_not_restore(self):
        api = FakeApi(fail_after=1)  # apply ok, take update fails
        session = render_fx.RenderFxSession(api).apply()
        self.assertFalse(session.apply_take(finale=True))
        self.assertFalse(session.apply_take(finale=False))
        self.assertIn("take_update_error", session.diagnostics)
        # Restore is still attempted (and carried over on failure).
        self.assertFalse(session.restore())
        self.assertTrue(render_fx.pending_restore())


class LutPresetTests(unittest.TestCase):
    def test_three_presets_generate_valid_distinct_luts(self):
        with tempfile.TemporaryDirectory() as tmp:
            texts = {}
            for preset in production_render.GRADE_LUT_PRESETS:
                path = production_render.write_grade_lut(
                    Path(tmp) / f"{preset}.cube", size=4, preset=preset)
                self.assertEqual(
                    production_render.find_grade_lut(path), path)
                texts[preset] = Path(path).read_text(encoding="ascii")
                self.assertIn(f'TITLE "montage {preset} grade',
                              texts[preset])
            self.assertEqual(len(set(texts.values())), 3)

    def test_preset_directions(self):
        green = [0.2, 0.8, 0.2]
        warm = production_render._lut_preset_rgb(list(green), "warm")
        cut = production_render._lut_preset_rgb(list(green), "greencut")
        self.assertLess(cut[1], warm[1])
        bright = [0.9, 0.85, 0.8]
        sun = production_render._lut_preset_rgb(list(bright), "sun")
        warm_b = production_render._lut_preset_rgb(list(bright), "warm")
        self.assertGreater(sun[0], warm_b[0])
        self.assertLess(sun[2], warm_b[2])

    def test_unknown_preset_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(Exception):
                production_render.write_grade_lut(
                    Path(tmp) / "x.cube", size=2, preset="neon")


if __name__ == "__main__":
    unittest.main()
