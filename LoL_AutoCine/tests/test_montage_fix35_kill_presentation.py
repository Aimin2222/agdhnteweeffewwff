"""fix35-C: kill presentation from research/kill-presentation-patterns.md.

Pins, with synthetic data only:
- deep selective slow: quiet none, medium 0.55x, hot 0.40x,
  finale / multi-kill final kill 0.30x; entry 1.2s before the
  kill, minimum 0.2s after it, exit complete 1.5s after it;
  kill frame and both endpoints fixed (duration / beat / sync
  unchanged, compensation spread over each side);
- shallow music duck: depth cap 0.35, stop only on the finale /
  drop-aligned final kill, ordinary kills shallow or none;
- zoom peak phased onto the slow-motion minimum;
- flash suppressed: one punctuation at most from the effect
  menu (fix44), flash on at most one shot in three (finale
  excepted), chroma only as that single punctuation;
- fix44 accent budget: ordinary kills keep one main accent
  (usually the slow dip), so duck/callout are pruned unless
  they win; fix63 keeps the zoom punch outside the budget on
  medium/hot/highlight shots; the finale stop is never pruned;
- scene-boundary stillness from the speed profile edges;
- kill SFX never: sfx_volume is always 0.
"""
import unittest

from montage_studio.auto_judgment import _shot_effects
from montage_studio.planner import FPS
from montage_studio.presentation import (
    MUSIC_DUCK_DEPTH, MUSIC_DUCK_MAX_DEPTH, SLOW_ENTRY_SECONDS,
    SLOW_EXIT_SECONDS, SLOW_MIN_OFFSET_SECONDS, SLOW_MIN_SPEED,
    build_presentation, speed_breakpoints, validate_presentation)


def _shot(length=360, kills=(240,), start=0):
    return {"output_start": start, "output_end": start + length,
            "anchor_output": start + kills[-1],
            "events": [{"role": "kill", "output_frame": start + k}
                       for k in kills]}


def _pres(tier="hot", shot=None, **row):
    base = {"tier": tier, "energy": 0.9, "index": 0, "bpm": 140}
    base.update(row)
    return build_presentation(shot or _shot(), base, ())


def _slopes(points):
    return [(b[1] - a[1]) / (b[0] - a[0])
            for a, b in zip(points, points[1:])]


def _slope_at(points, out_frame):
    for a, b in zip(points, points[1:]):
        if a[0] <= out_frame < b[0]:
            return (b[1] - a[1]) / (b[0] - a[0])
    raise AssertionError(out_frame)


class SlowDepthTests(unittest.TestCase):
    def test_constants_pin_the_research_values(self):
        self.assertEqual(SLOW_MIN_SPEED,
                         {"medium": 0.55, "hot": 0.45, "finale": 0.40})
        self.assertEqual(SLOW_ENTRY_SECONDS, 1.2)
        self.assertEqual(SLOW_MIN_OFFSET_SECONDS, 0.2)
        self.assertEqual(SLOW_EXIT_SECONDS, 1.5)

    def test_quiet_has_no_slow(self):
        self.assertNotIn("speed", _pres(tier="quiet"))

    def test_tier_depths_reached_in_rendered_map(self):
        # Segment slopes of the piecewise map (what render warps
        # by) reach the target depth within integer-frame
        # quantisation, on a shot with room for the full exit.
        cases = [("medium", {}, 360, (240,), 0.55),
                 ("hot", {}, 360, (240,), 0.45),
                 ("hot", {"is_final": True}, 510, (240,), 0.40),
                 ("medium", {"multi_kill": True}, 390,
                  (180, 300), 0.45)]  # short tail: slope quantises to ~0.50
        for tier, row, length, kills, target in cases:
            pres = _pres(tier=tier, shot=_shot(length, kills), **row)
            points = pres["speed"]["breakpoints"]
            # fix56 landing shape: the global minimum is the
            # hit-stop segment at impact (~0.22-0.33x, deeper
            # than every tier target but never a freeze), while
            # the tier depth itself shows at kill+0.2s on the
            # afterglow rise.
            self.assertLessEqual(min(_slopes(points)), 0.34,
                                 (tier, row))
            self.assertGreaterEqual(min(_slopes(points)), 0.20,
                                    (tier, row))
            kill = kills[-1]
            self.assertLessEqual(_slope_at(points, kill + 12),
                                 target + 0.11, (tier, row))
            self.assertGreaterEqual(_slope_at(points, kill + 12),
                                    target - 0.06, (tier, row))

    def test_multi_kill_anchors_on_final_kill(self):
        pres = _pres(tier="medium", shot=_shot(390, (180, 300)),
                     multi_kill=True)
        self.assertEqual(pres["speed"]["kill_frame"], 300)
        self.assertIn([300, 300], pres["speed"]["breakpoints"])

    def test_kill_frame_and_endpoints_fixed(self):
        for length, kill, target in ((360, 240, 0.55),
                                     (360, 240, 0.40),
                                     (510, 240, 0.30),
                                     (300, 240, 0.40)):
            points = speed_breakpoints(length, kill, 1.0,
                                       min_speed=target)
            self.assertEqual(points[0], [0, 0])
            self.assertEqual(points[-1], [length, length])
            self.assertIn([kill, kill], points)
            # Monotonic on both axes: no source frame is skipped
            # or replayed, duration is exactly preserved.
            self.assertTrue(all(b[0] > a[0] and b[1] > a[1]
                                for a, b in zip(points, points[1:])))
            self.assertLessEqual(len(points), 64)

    def test_entry_minimum_and_exit_landmarks(self):
        kill = 240
        points = speed_breakpoints(510, kill, 1.0, min_speed=0.30)
        # Entry starts 1.2s before the kill: still at the
        # compensation plateau there, clearly slowing by -0.6s,
        # readable (not frozen) at the kill instant.
        entry = kill - int(SLOW_ENTRY_SECONDS * FPS)
        self.assertIn(entry, [p[0] for p in points])
        self.assertGreater(_slope_at(points, entry - 12), 0.95)
        self.assertLess(_slope_at(points, kill - 36), 1.0)
        self.assertLess(_slope_at(points, kill - 12),
                        _slope_at(points, kill - 36))
        self.assertGreater(_slope_at(points, kill - 12), 0.5)
        # Minimum segment contains kill + 0.2s.
        minimum = kill + int(SLOW_MIN_OFFSET_SECONDS * FPS)
        self.assertIn(minimum, [p[0] for p in points])
        # fix56: by kill+0.2s the afterglow is already rising
        # (~0.42x); the deepest segment is the hit-stop just
        # after impact (~0.22x), not the old bowl minimum.
        self.assertLessEqual(_slope_at(points, minimum), 0.45)
        self.assertAlmostEqual(min(_slopes(points)), 0.22,
                               delta=0.05)
        # Exit complete by kill + 1.5s: back above 1.0 (the
        # compensation plateau that keeps the duration fixed),
        # having risen monotonically through the exit window.
        exit_done = kill + int(SLOW_EXIT_SECONDS * FPS)
        self.assertIn(exit_done, [p[0] for p in points])
        self.assertGreater(_slope_at(points, exit_done), 1.0)
        exit_slopes = [_slope_at(points, kill + offset)
                       for offset in (12, 36, 60, 84)]
        self.assertEqual(exit_slopes, sorted(exit_slopes))

    def test_compensation_is_spread_not_a_burst(self):
        # Finale with a long tail: compensation stays a low
        # plateau.  Even a short-tailed hot shot stays bounded.
        finale = speed_breakpoints(510, 240, 1.0, min_speed=0.30)
        self.assertLessEqual(max(_slopes(finale)), 1.25)
        hot = speed_breakpoints(360, 240, 1.0, min_speed=0.40)
        self.assertLessEqual(max(_slopes(hot)), 1.55)
        # The pre-kill side (long lead-in) barely speeds up.
        pre = [s for (a, _b), s in zip(zip(hot, hot[1:]),
                                       _slopes(hot)) if a[0] < 168]
        self.assertLessEqual(max(pre), 1.15)

    def test_short_or_zero_factor_has_no_ramp(self):
        self.assertIsNone(speed_breakpoints(90, 45, 1.0))
        self.assertIsNone(speed_breakpoints(360, 240, 0.0,
                                            min_speed=0.40))
        self.assertIsNone(speed_breakpoints(360, 20, 1.0))

    def test_boundary_stillness_at_shot_edges(self):
        points = speed_breakpoints(510, 240, 1.0, min_speed=0.30)
        slopes = _slopes(points)
        self.assertLess(slopes[0], 0.9)    # slow in
        self.assertLess(slopes[-1], 0.7)   # finale linger stop
        hot = _slopes(speed_breakpoints(360, 240, 1.0,
                                        min_speed=0.40))
        self.assertLess(hot[0], 0.9)
        self.assertLess(hot[-1], 0.9)


class MusicDuckTests(unittest.TestCase):
    def test_depth_cap_and_shallow_normal_kills(self):
        self.assertEqual(MUSIC_DUCK_MAX_DEPTH, 0.35)
        self.assertEqual(MUSIC_DUCK_DEPTH,
                         {"quiet": 0.0, "medium": 0.12, "hot": 0.20})
        for tier in ("quiet", "medium", "hot"):
            pres = _pres(tier=tier)
            event = pres["audio_events"][0]
            self.assertFalse(event["stop"], tier)  # hot never stops
            # fix44: the duck is an accent; on an ordinary kill
            # the slow dip (or callout, quiet) wins the one slot
            # and the duck is pruned to depth 0, never stacked.
            if "duck" in pres["selection"]["chosen"]:
                self.assertEqual(event["depth"],
                                 MUSIC_DUCK_DEPTH[tier])
            else:
                if tier != "quiet":
                    self.assertIn("duck",
                                  pres["selection"]["dropped"])
                self.assertEqual(event["depth"], 0.0)
            self.assertLessEqual(event["depth"], 0.35)

    def test_stop_only_finale_or_drop_final_kill(self):
        finale = _pres(is_final=True)["audio_events"][0]
        self.assertTrue(finale["stop"])
        self.assertEqual(finale["depth"], 0.35)
        # A drop-aligned non-finale kill: the slow dip wins the
        # one accent slot (fix44), so the stop is pruned rather
        # than stacked on top of the slow.
        drop_pres = _pres(climax_aligned=True)
        drop = drop_pres["audio_events"][0]
        self.assertIn("duck", drop_pres["selection"]["dropped"])
        self.assertFalse(drop["stop"])
        self.assertEqual(drop["depth"], 0.0)
        # Multi-kill alone is not a stop; with the duck pruned
        # both events stay at depth 0 under the cap.
        events = _pres(shot=_shot(390, (180, 300)),
                       multi_kill=True)["audio_events"]
        self.assertEqual([e["stop"] for e in events], [False, False])
        self.assertTrue(all(e["depth"] == 0.0 for e in events))
        # In a finale multi-kill only the final kill stops.
        events = _pres(shot=_shot(510, (180, 240)),
                       multi_kill=True,
                       is_final=True)["audio_events"]
        self.assertEqual([e["stop"] for e in events], [False, True])

    def test_old_plan_deep_duck_is_clamped(self):
        cleaned = validate_presentation({"audio_events": [
            {"time": 1.0, "stop": True, "depth": 0.92,
             "sfx_volume": 0.8}]})
        self.assertEqual(cleaned["audio_events"][0]["depth"], 0.35)
        self.assertEqual(cleaned["audio_events"][0]["sfx_volume"], 0.0)

    def test_no_kill_sfx_ever(self):
        for tier in ("quiet", "medium", "hot"):
            for row in ({}, {"is_final": True},
                        {"climax_aligned": True, "multi_kill": True}):
                pres = _pres(tier=tier, shot=_shot(510, (180, 240)),
                             **row)
                for event in pres["audio_events"]:
                    self.assertEqual(event["sfx_volume"], 0.0)


class ZoomSyncTests(unittest.TestCase):
    def test_zoom_peak_on_slow_minimum(self):
        # fix44: on the finale the slow dip + music stop are the
        # two main accents.  fix63: the zoom punch is base
        # vocabulary on highlight shots, kept outside the
        # budget alongside the fix50 skill glow boost.
        # fix59: kill callout abolished.
        pres = _pres(is_final=True, shot=_shot(510, (240,)))
        self.assertEqual(pres["selection"]["chosen"],
                         ["slow", "duck", "glow_boost", "zoom"])
        self.assertNotIn("zoom", pres["selection"]["dropped"])
        self.assertIn("beat_motion", pres)
        self.assertEqual(pres["beat_motion"]["zoom"], 0.05)
        self.assertEqual(pres["glow"]["kill_boost"], 0.11)
        # The validator still caps any hand-written beat motion
        # at the renderer ceiling and forces shake to 0.
        out = validate_presentation({"beat_motion": {
            "period": 60 / 140, "phase": ((240 + 12) / FPS)
            % (60 / 140), "zoom": 0.035, "shake_px": 5.0}})
        self.assertEqual(out["beat_motion"]["zoom"], 0.035)
        self.assertEqual(out["beat_motion"]["shake_px"], 0.0)

    def test_zoom_lands_on_every_kill_fix63(self):
        # fix63 kill landing: hot/medium shots keep slow as the
        # main accent and the zoom punch outside the budget;
        # quiet shots carry the small punch when it wins.
        hot = _pres(tier="hot")
        self.assertIn("beat_motion", hot)
        self.assertEqual(hot["beat_motion"]["zoom"], 0.05)
        self.assertIn("zoom", hot["selection"]["chosen"])
        quiet = _pres(tier="quiet")
        self.assertIn("beat_motion", quiet)
        self.assertEqual(quiet["beat_motion"]["zoom"], 0.03)
        self.assertEqual(quiet["beat_motion"]["shake_px"], 0.0)
        # At a drop boundary on medium, slow/duck may outrank
        # the punch for the main slot, but fix63 retention
        # keeps it as base vocabulary.
        drop = _pres(tier="medium", climax_aligned=True)
        self.assertIn("beat_motion", drop)
        self.assertEqual(drop["beat_motion"]["zoom"], 0.045)
        self.assertNotIn("zoom", drop["selection"]["dropped"])


class FlashSuppressionTests(unittest.TestCase):
    def test_one_punctuation_and_no_chroma(self):
        # fix44 effect menu: exactly one punctuation chosen by
        # tier/index/music; chroma may appear only as that
        # single punctuation, capped, never stacked.
        for tier in ("quiet", "medium", "hot"):
            for index in range(9):
                effects = _shot_effects(tier, 0.9, index, False, False)
                self.assertLessEqual(len(effects), 1, (tier, index))
                if "chroma_leak" in effects:
                    self.assertEqual(set(effects), {"chroma_leak"})
                    self.assertLessEqual(effects["chroma_leak"], 0.12)
                if "flash" in effects:
                    self.assertLessEqual(effects["flash"], 0.18)

    def test_flash_at_most_one_shot_in_three(self):
        for tier in ("medium", "hot"):
            flashes = sum(
                "flash" in _shot_effects(tier, 0.9, index,
                                         False, False)
                for index in range(9))
            # Menu rotation (fix46, film_burn removed): flash
            # at most three in nine, i.e. one shot in three.
            self.assertEqual(flashes, 2 if tier == "medium" else 3,
                             tier)
            self.assertLessEqual(flashes, 3, tier)
        self.assertEqual(
            sum("flash" in _shot_effects("quiet", 0.9, index,
                                         False, False)
                for index in range(9)), 0)

    def test_finale_keeps_single_flash(self):
        for index in range(6):
            effects = _shot_effects("hot", 0.9, index, True, True)
            self.assertEqual(set(effects), {"flash"})


if __name__ == "__main__":
    unittest.main()
