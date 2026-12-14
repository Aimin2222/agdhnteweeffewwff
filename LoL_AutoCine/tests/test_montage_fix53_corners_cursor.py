"""fix53b: corner darkness + cursor/HUD left in frame (2113).

Harsh review 2113: corners/centre 0.69-0.77 (reference
1.18-1.40) is the main cause of the sunken colour; Gemini:
cursor/HUD left in frame.  The source frame itself is
corner-dark -- replay-only had the corner lift forced to 0.
"""
import unittest

from montage_studio import hud
from montage_studio.cursor_park import CursorPark
from montage_studio.presentation import build_presentation
from montage_studio.production import _replayonly_styles
from montage_studio.production_render import _effect_filters, effect_filter

SHOT = {"output_start": 0, "output_end": 360, "anchor_output": 240,
        "shot_id": "shot-002",
        "events": [{"role": "kill", "output_frame": 240}]}


def _pres():
    return build_presentation(
        SHOT, {"tier": "hot", "energy": 0.9, "index": 0,
               "is_final": False, "climax_aligned": False,
               "bpm": 128}, ())


class CornerLiftTests(unittest.TestCase):
    def test_haze_corner_lift_on_every_version(self):
        self.assertEqual(_pres()["glow"]["haze"], 0.15)
        vf = effect_filter(
            {"style": "cinematic", "grade": 0.28, "accent": 0.0,
             "presentation": _pres()}, SHOT, size=(640, 360))
        self.assertIn("vignette=angle=0.407:mode=backward", vf)  # fix56 stronger lift
        # Replay-only no longer forces the lift to 0.
        styles = _replayonly_styles(
            {"shot-001": {"style": "cinematic", "grade": 0.28,
                          "accent": 0.0, "presentation": {}}})
        glow = styles["shot-001"]["presentation"]["glow"]
        self.assertEqual(glow["haze"], 0.15)
        self.assertEqual(glow["base"], 0.05)
        # A weaker stored haze is floored, a stronger kept.
        styles = _replayonly_styles(
            {"shot-001": {"style": "cinematic", "grade": 0.28,
                          "accent": 0.0,
                          "presentation": {"glow": {
                              "base": 0.05, "kill_boost": 0.05,
                              "decay_seconds": 1.2, "haze": 0.20}}}})
        self.assertEqual(
            styles["shot-001"]["presentation"]["glow"]["haze"], 0.20)

    def test_manual_vignette_capped_faint(self):
        for k in (0.2, 0.5, 1.0):
            joined = " ".join(
                _effect_filters({"vignette_fx": k}, SHOT, (1920, 1080)))
            angle = float(joined.split("vignette=angle=")[1][:5])
            self.assertLessEqual(angle, 0.10 + 1e-9)


class _Api:
    """Render API whose set_render ignores interfaceMinimap."""

    def __init__(self, ignore=()):
        self.state = {k: True for k in hud.ALL_FLAGS}
        self.ignore = set(ignore)
        self.writes = 0

    def render(self):
        return dict(self.state)

    def set_render(self, **vals):
        self.writes += 1
        for k, v in vals.items():
            if k not in self.ignore:
                self.state[k] = v


class HudReadbackTests(unittest.TestCase):
    def setUp(self):
        hud.clear_pending_restore()

    def tearDown(self):
        hud.clear_pending_restore()

    def test_all_flags_hidden_confirmed(self):
        session = hud.HudSession(_Api(), False).hide()
        self.assertTrue(session.hide_confirmed)
        self.assertEqual(session.readback_wrong, [])

    def test_minimap_left_visible_is_detected_and_retried(self):
        api = _Api(ignore={"interfaceMinimap"})
        session = hud.HudSession(api, False).hide()
        self.assertFalse(session.hide_confirmed)
        self.assertEqual(session.readback_wrong, ["interfaceMinimap"])
        self.assertEqual(api.writes, 2)  # one retry


class CursorParkTests(unittest.TestCase):
    def _ops(self, pos=(500, 400), size=(1920, 1080)):
        state = {"pos": pos, "shown": []}

        def get_pos():
            return state["pos"]

        def set_pos(x, y):
            state["pos"] = (x, y)

        def show(visible):
            state["shown"].append(visible)
            return -1 if not visible else 0

        return state, (get_pos, set_pos, lambda: size, show)

    def test_parks_bottom_right_and_restores(self):
        state, ops = self._ops()
        with CursorPark(ops=ops) as park:
            self.assertTrue(park.parked)
            self.assertEqual(state["pos"], (1919, 1079))
        self.assertEqual(state["pos"], (500, 400))
        self.assertEqual(state["shown"], [False, True])

    def test_user_moved_cursor_is_not_yanked_back(self):
        state, ops = self._ops()
        with CursorPark(ops=ops):
            state["pos"] = (100, 100)  # user moved it
        self.assertEqual(state["pos"], (100, 100))

    def test_disabled_and_failure_are_noops(self):
        state, ops = self._ops()
        with CursorPark(ops=ops, enabled=False) as park:
            self.assertFalse(park.parked)
        self.assertEqual(state["pos"], (500, 400))

        def boom():
            raise OSError("no cursor")

        with CursorPark(ops=(boom, boom, boom, boom)) as park:
            self.assertFalse(park.parked)  # filming continues


if __name__ == "__main__":
    unittest.main()
