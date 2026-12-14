"""Kill/assist choice, visible kill moment, janetto-style variety.

PC feedback 2026-12-11 (after the Gallery camera values removed
the jerkiness): make kill-only vs kill+assist selectable, show
the kill scene itself, and stop repeating the same expression --
janetto-style camera (low angular speed, one orbit direction,
long finale linger).  Synthetic data only; no real player names.
"""
from __future__ import annotations

import unittest

from montage_studio.auto_judgment import _shot_effects
from montage_studio.capture_bridge import (
    ANGULAR_SPEED_CAP, SCENE_STYLES, choose_scene_camera)
from montage_studio.planner import FPS, Impact, Preferences, Sync, make_plan
from montage_studio.production_render import (
    _effect_filters, cutaway_ranges, effect_filter, protected_ranges)

SYNC = Sync(0.0, 10.0, 960.0, 970.0)
VIDEO_FRAMES = 970 * FPS
BEATS = [0.5 * k for k in range(240)]


def _impacts(rows=((250.0, "kill"), (430.0, "assist"),
                   (700.0, "kill"), (800.0, "kill"))):
    return [Impact(str(i + 1), t, round((t + 10.0) * FPS), role)
            for i, (t, role) in enumerate(rows)]


def _shot(shot_id="shot-001", anchor=120, end=216, finale_tail=False):
    return {"shot_id": shot_id, "output_start": 0, "output_end": end,
            "anchor_output": anchor, "finale_tail": finale_tail,
            "events": [{"output_frame": anchor, "role": "kill"}]}


class SceneScopeTests(unittest.TestCase):
    def test_kill_only_is_default(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS,
                         120 * FPS)
        roles = [e["role"] for s in plan["shots"] for e in s["events"]]
        self.assertNotIn("assist", roles)
        self.assertEqual(roles.count("kill"), 3)

    def test_kill_plus_assist_when_selected(self):
        plan = make_plan(
            _impacts(), SYNC, VIDEO_FRAMES, BEATS, 120 * FPS,
            preferences=Preferences(include_assists=True))
        roles = [e["role"] for s in plan["shots"] for e in s["events"]]
        self.assertEqual(roles.count("assist"), 1)
        self.assertEqual(roles.count("kill"), 3)


class KillVisibleTests(unittest.TestCase):
    def test_protected_window_wider_around_kill(self):
        # -1.2s / +1.4s around the kill at frame 120.
        self.assertEqual(protected_ranges(_shot()), [(48, 204)])
        ranges = cutaway_ranges(_shot())
        self.assertEqual(ranges, [(0, 48)])  # short tail blink removed; tail stays recording
        # Gameplay covers most of the shot; 3D is the accent.
        filmed = sum(b - a for a, b in ranges)
        self.assertGreater(204 - 48, filmed * 2)

    def test_kill_moment_effects_start_after_the_kill(self):
        style = {"style": "cinematic", "grade": 0.38, "accent": 0.34,
                 "effects": {"flash": 0.3, "glitch": 0.25,
                             "chroma_leak": 0.25, "zoom_blur": 0.25,
                             "radial_blur": 0.25}}
        vf = effect_filter(style, _shot())
        # Kill at 2.0s; the one-punctuation gate runs kill+0.10s
        # to kill+0.45s, never before the kill.  The stacked
        # flash/glitch/chroma/zoom/radial input collapses to a
        # single punctuation (chroma, capped at 3px).
        self.assertIn("between(t,2.100,2.450)", vf)
        self.assertNotIn("between(t,1.700", vf)
        self.assertIn("rgbashift=rh=3:bh=-3", vf)
        self.assertEqual(vf.count("rgbashift="), 1)
        self.assertNotIn("noise=", vf)
        self.assertNotIn("tmix=", vf)

    def test_focus_blur_only_in_aftermath(self):
        filters = _effect_filters({"focus_blur": 0.2}, _shot(),
                                  (1920, 1080))
        joined = " ".join(filters)
        self.assertIn("gblur", joined)
        self.assertIn("enable='gt(t,3.000)'", joined)

    def test_plan_keeps_a_second_around_each_kill(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS,
                         120 * FPS)
        for shot in plan["shots"]:
            for event in shot["events"]:
                self.assertGreaterEqual(
                    event["output_frame"] - shot["output_start"], FPS)
                self.assertGreaterEqual(
                    shot["output_end"] - event["output_frame"], FPS)


class JanettoCameraTests(unittest.TestCase):
    def test_angular_speed_cap_shrinks_arc_on_short_shots(self):
        _, params, reason = choose_scene_camera(
            ["kill"], 0.0, False, SCENE_STYLES,
            scene_index=0, shot_seconds=3.6)
        mean_speed = 2 * params["motion_arc"] / 3.6
        self.assertLessEqual(mean_speed, ANGULAR_SPEED_CAP + 1e-9)
        self.assertIn("角速度上限", reason)

    def test_long_finale_tail_carries_bigger_arc(self):
        _, short, _ = choose_scene_camera(
            ["kill"], 0.0, True, SCENE_STYLES, shot_seconds=3.6)
        _, long, _ = choose_scene_camera(
            ["kill"], 0.0, True, SCENE_STYLES, shot_seconds=6.5)
        self.assertGreater(long["motion_arc"], short["motion_arc"])
        self.assertLessEqual(2 * long["motion_arc"] / 6.5,
                             ANGULAR_SPEED_CAP + 1e-9)

    def test_variety_cycle_changes_expression(self):
        seen = []
        for index in range(4):
            _, params, reason = choose_scene_camera(
                ["kill"], 0.0, False, SCENE_STYLES,
                scene_index=index, shot_seconds=10.0)
            seen.append((params["motion_arc"], params["motion_dolly"]))
        self.assertEqual(len(set(seen)), 4)

    def test_orbit_direction_never_reverses(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS,
                         120 * FPS)
        for shot in plan["shots"]:
            yaws = [k["yaw"] for k in shot["camera"]["scene_keyframes"]]
            # The sweep starts slightly opposite and peaks on the
            # same side every scene (no parity flip of direction).
            peak = max(yaws, key=abs)
            self.assertGreater(peak, 0)

    def test_finale_gets_long_tail(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS,
                         120 * FPS)
        finale = plan["shots"][-1]
        self.assertTrue(finale["finale_tail"])
        tail = (finale["output_end"] - finale["anchor_output"]) / FPS
        # fix54 density + fix56 afterglow: the finale tail is
        # 1.5s -- 0.4s afterglow plus the fade window -- not
        # the old 3s+ linger that dragged the ending.
        self.assertGreaterEqual(tail, 1.5)


class VarietyTests(unittest.TestCase):
    def test_medium_effects_vary_by_scene(self):
        recipes = [tuple(sorted(_shot_effects(
            "medium", 0.5, index, False, False))) for index in range(3)]
        self.assertEqual(len(set(recipes)), 3)

    def test_finale_effects_are_linger_style(self):
        effects = _shot_effects("hot", 0.8, 5, False, True)
        # Linger is camera pull-back + long fade + glow (in
        # presentation), not stacked effects: the finale recipe
        # is a single flash punctuation.  Focus blur / dark
        # vignette / glitch are out of the auto vocabulary.
        self.assertEqual(set(effects), {"flash"})
        self.assertLessEqual(effects["flash"], 0.20)
        self.assertNotIn("focus_blur", effects)
        self.assertNotIn("vignette_fx", effects)
        self.assertNotIn("glitch", effects)

    def test_transition_fades_vary_and_finale_eases_out(self):
        style = {"style": "cinematic", "grade": 0.38, "accent": 0.34,
                 "effects": {"glint": 0.2}}
        plain = effect_filter(style, _shot("shot-001"))
        dip = effect_filter(style, _shot("shot-002"))
        out = effect_filter(style, _shot("shot-003"))
        # Mist dips (fix38/fix43), never fade through black:
        # plain has no dip, dip eases in and out, out only out.
        self.assertNotIn("fade=", plain)
        self.assertNotIn("-0.16*", plain)
        self.assertIn("eq=brightness='min(-0.16*", dip)
        self.assertIn("-0.16*max(0,(t-3.3000)/0.3)", out)
        self.assertNotIn("min(-0.16*", out)
        finale = effect_filter(
            style, _shot("shot-004", end=420, finale_tail=True))
        # Finale mist ease-out over the last 1.2s, capped
        # -0.12 (fix56: no double-darkening with the haze).
        self.assertNotIn("fade=", finale)
        self.assertIn("-0.12*clip((t-5.8000)/1.2000,0,1)", finale)

    def test_clean_path_has_no_fade(self):
        style = {"style": "clean", "grade": 0.18, "accent": 0.0}
        self.assertNotIn("fade=", effect_filter(style, _shot("shot-002")))


if __name__ == "__main__":
    unittest.main()


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_has_display(), "no display (run under xvfb-run)")
class SceneScopeGuiTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        import tkinter as tk
        from montage_studio.desktop import Studio
        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_radio_and_checkbox_stay_in_sync(self):
        studio = self.studio
        # Default: kill only.
        self.assertEqual(studio.simple_scene_scope.get(), "kill")
        self.assertFalse(studio.simple_include_assists.get())
        # Radio -> checkbox + flows.
        studio.simple_scene_scope.set("kill_assist")
        studio._on_simple_scene_scope()
        self.assertTrue(studio.simple_include_assists.get())
        self.assertTrue(studio.dor_flow.include_assists)
        self.assertTrue(studio.replay_flow.include_assists)
        # Checkbox -> radio.
        studio.simple_include_assists.set(False)
        studio._on_simple_include_assists()
        self.assertEqual(studio.simple_scene_scope.get(), "kill")
        self.assertFalse(studio.dor_flow.include_assists)
