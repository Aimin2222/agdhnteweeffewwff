"""fix48: victim framing, duplicate QA, HP OFF, game-audio gate,
name-plate, sync precision, rationing, wave composition."""
import math
import unittest

import numpy as np

from montage_studio import hud, media
from montage_studio.auto_judgment import _apply_rationing
from montage_studio.music import refine_beat_attacks
from montage_studio.planner import Impact, Sync, make_plan
from montage_studio.production_render import callout_text
from montage_studio.sequence_capture import (
    build_sequence_keyframes, framing_required_distance,
    victim_focus_weight, victim_framing_stats)


class _Plan:
    def offset_at(self, t):
        return (0.0, 600.0, -800.0)

    def rotation_at(self, t):
        return {"x": 0.0, "y": 37.0, "z": 0.0}

    def fov_at(self, t):
        return 58.0


class VictimFramingTests(unittest.TestCase):
    def test_weight_midpoint_at_kill(self):
        # fix59 A4 (kept in fix60): unknown separation keeps the
        # hero-centred 0.35; a far victim eases to the 0.5 midpoint.
        self.assertEqual(victim_focus_weight(8.0, 10.0), 0.0)
        self.assertEqual(victim_focus_weight(10.0, 10.0), 0.35)
        self.assertEqual(victim_focus_weight(10.0, 10.0, 1200.0), 0.5)
        self.assertEqual(victim_focus_weight(12.5, 10.0), 0.0)

    def test_distance_factor_grows_with_separation(self):
        # fix60: victim_distance_factor deleted; the solver's
        # framing pull-back (15% margin) replaces it.
        def required(sep):
            return framing_required_distance(
                (0.0, 600.0, -800.0), (sep / 2.0, 0.0, 0.0),
                [(0.0, 0.0, 0.0), (float(sep), 0.0, 0.0)], 58.0)
        self.assertLess(required(300), required(900))
        self.assertLess(required(900), required(1400))

    def test_sequence_focus_moves_to_midpoint_and_pulls_back(self):
        target = [(float(t), (0.0, 0.0, 0.0)) for t in range(0, 21)]
        victim = [(float(t), (1200.0, 0.0, 0.0)) for t in range(0, 21)]
        seq = build_sequence_keyframes(
            target, _Plan(), 0.0, 20.0,
            victim_tracks=[(10.0, victim)], min_elevation_deg=40.0)
        pos = {round(k["time"]): k["value"]
               for k in seq["cameraPosition"]}
        # Away from kill: target-centred.
        self.assertAlmostEqual(pos[2]["x"], 0.0, delta=30)
        # At kill: focus is the killer/victim midpoint x=600.
        # fix63 removed the centre clamp that dragged focus
        # back toward the subject (it invalidated the framing
        # distance and pushed the victim out of frame).
        self.assertAlmostEqual(pos[10]["x"], 600.0, delta=30)
        dist = math.sqrt(pos[10]["y"] ** 2
                         + (pos[10]["z"]) ** 2)
        # fix63 framing pull-back is uncapped (no distance
        # ceiling / occupancy lower bound): the camera goes
        # at least the plain 1000 plan distance so both
        # champions stay inside the screen margin.
        self.assertGreaterEqual(dist, 950.0)
        # Elevation floor 40deg.
        elev = math.degrees(math.atan2(
            pos[10]["y"], abs(pos[10]["z"])))
        self.assertGreaterEqual(elev, 39.0)

    def test_framing_stats(self):
        target = [(0.0, (0, 0, 0)), (20.0, (0, 0, 0))]
        victim = [(0.0, (900, 0, 0)), (20.0, (900, 0, 0))]
        stats = victim_framing_stats(target, [(10.0, victim)])
        self.assertEqual(stats["kills"][0]["separation"], 900.0)


class HudOffTests(unittest.TestCase):
    def test_defaults_off(self):
        self.assertFalse(hud.hide_values()["healthBarChampions"])
        self.assertTrue(
            hud.hide_values(True)["healthBarChampions"])

    def test_readback_mismatch_not_confirmed(self):
        class Api:
            def __init__(self):
                self.state = {"healthBarChampions": True}

            def render(self):
                return dict(self.state)

            def set_render(self, **kw):
                pass  # silently ignored write

        session = hud.HudSession(Api(), False).hide()
        self.assertFalse(session.hide_confirmed)
        self.assertTrue(session.readback["healthBarChampions"])

    def test_readback_match_confirmed(self):
        class Api:
            def __init__(self):
                self.state = {"healthBarChampions": True}

            def render(self):
                return dict(self.state)

            def set_render(self, **kw):
                self.state.update(kw)

        session = hud.HudSession(Api(), False).hide()
        self.assertTrue(session.hide_confirmed)


class GameAudioTests(unittest.TestCase):
    def test_gate_expression(self):
        shots = [{"events": [{"output_frame": 600}]}]
        expr = media.game_audio_volume_expr(shots)
        self.assertIn("0.12+0.13*min(1,between(t,9.200,10.800))",
                      expr)

    def test_no_events_base(self):
        self.assertEqual(media.game_audio_volume_expr([]), "0.12")


class NamePlateTests(unittest.TestCase):
    def test_victim_name_in_callout(self):
        shot = {"events": [{"role": "kill", "victim": "Ahri"}]}
        self.assertEqual(callout_text(shot), "KILL  Ahri")


class SyncTests(unittest.TestCase):
    def test_attack_refinement_snaps_to_rise(self):
        rate = 11025
        y = np.zeros(rate * 8, dtype=np.float32)
        for beat in (1.03, 2.03, 3.03, 4.03, 5.03):
            start = int(beat * rate)
            y[start:start + 2000] = 0.8
        refined = refine_beat_attacks(
            y, rate, [1.0, 2.0, 3.0, 4.0, 5.0])
        for got, want in zip(refined, (1.03, 2.03, 3.03, 4.03, 5.03)):
            self.assertAlmostEqual(got, want, delta=0.02)


class RationingTests(unittest.TestCase):
    def test_total_three(self):
        judged = []
        for i in range(6):
            judged.append({
                "score": 0.5 + i * 0.05, "is_final": i == 5,
                "position": "opening" if i == 0 else "middle",
                "presentation": {
                    "speed": {}, "beat_motion": {},
                    "selection": {"chosen": ["slow", "zoom"],
                                  "dropped": []},
                    "slow_judgment": {"applied": True, "codes": [],
                                      "reason": "x", "placement": None, "score": 0.5}},
                "slow_judgment": None, "reasons": []})
        result = _apply_rationing(judged)
        self.assertEqual(result["kept"], 3)
        remaining = sum(
            ("speed" in r["presentation"])
            + ("beat_motion" in r["presentation"]) for r in judged)
        self.assertEqual(remaining, 3)


class WaveTests(unittest.TestCase):
    def test_wave_recorded_not_applied_match_time_forward(self):
        sync = Sync(0, 0, 600, 600)
        events = [
            Impact("1", 100, 6000, "kill", victim="A"),
            Impact("2", 200, 12000, "kill", victim="B"),
            Impact("3", 201, 12060, "kill", victim="C"),
            Impact("4", 300, 18000, "kill", victim="D"),
            Impact("5", 301, 18060, "kill", victim="E"),
            Impact("6", 302, 18120, "kill", victim="F"),
        ]
        beats = [float(t) for t in range(0, 120, 1)]
        plan = make_plan(events, sync, 36000, beats, 7200)
        victims = [s["events"][0]["victim"] for s in plan["shots"]]
        # Groups: A(1) B/C(2) D/E/F(3).  Wave reorder (open
        # 2nd-best, close best) conflicts with match-time-forward
        # policy, so it is recorded only: shots stay A, B, D.
        self.assertEqual(victims, ["A", "B", "D"])
        wave = plan["beat_alignment"]["wave_order"]
        self.assertIsNotNone(wave)
        self.assertFalse(wave["applied"])
        self.assertEqual(wave["opening_group"], 1)
        self.assertEqual(wave["closing_group"], 2)
        self.assertEqual(wave["order"], [1, 0, 2])
        self.assertTrue(
            plan["beat_alignment"]["kill_hit_diff_ms"])


if __name__ == "__main__":
    unittest.main()
