"""fix35-D: slow-motion only where it fits, placed by judgment.

Aimin 2026-12-12 15:40/15:41: slow is not put on every kill --
BPM, beat placement and the scene decide, and the dip minimum
may sit before the kill (approach / skill), just after it, or
in the post-kill linger.  The decision, placement and reason
(Japanese + machine-readable codes) are recorded in the plan.
Synthetic data only.
"""
import unittest

from montage_studio.auto_judgment import build_auto_judgment, styles_for_plan
from montage_studio.planner import FPS, PlanError
from montage_studio.presentation import (
    SLOW_MIN_SCORE, build_presentation, judge_slow_motion,
    speed_breakpoints, validate_presentation)

BASE_STYLE = {"style": "cinematic", "grade": 0.55, "accent": 0.45}  # fix63


def _shot(length=360, kills=(240,), start=0):
    return {"output_start": start, "output_end": start + length,
            "anchor_output": start + kills[-1],
            "events": [{"role": "kill", "output_frame": start + k}
                       for k in kills]}


def _pres(tier="hot", shot=None, beats=(), downbeats=(), **row):
    base = {"tier": tier, "energy": 0.9, "index": 0, "bpm": 140}
    base.update(row)
    return build_presentation(shot or _shot(), base, beats,
                              downbeat_frames=downbeats)


def _slopes(points):
    return [(b[1] - a[1]) / (b[0] - a[0])
            for a, b in zip(points, points[1:])]


def _slope_at(points, out_frame):
    for a, b in zip(points, points[1:]):
        if a[0] <= out_frame < b[0]:
            return (b[1] - a[1]) / (b[0] - a[0])
    raise AssertionError(out_frame)


class SlowJudgmentTests(unittest.TestCase):
    def test_fast_bpm_and_beat_mismatch_no_slow_reason_recorded(self):
        # BPM 190, kill between beats (nearest beat 7 frames off
        # a 19-frame period): deep slow would break the 音ハメ.
        pres = _pres(tier="medium", energy=0.6, bpm=190,
                     beats=list(range(0, 720, 19)))
        self.assertNotIn("speed", pres)
        judgment = pres["slow_judgment"]
        self.assertFalse(judgment["applied"])
        self.assertIsNone(judgment["placement"])
        self.assertIn("bpm_very_fast", judgment["codes"])
        self.assertIn("beat_misaligned", judgment["codes"])
        self.assertLess(judgment["score"], SLOW_MIN_SCORE)
        self.assertTrue(judgment["reason"].startswith("スローなし"))
        self.assertIn("音ハメ", judgment["reason"])
        # Every other presentation family is kept at normal
        # speed (fix59: kill callout abolished, so no callout;
        # fix63: medium zoom punch kept outside the budget).
        for key in ("grade", "glow", "beat_motion", "transition",
                    "audio_events"):
            self.assertIn(key, pres)
        self.assertNotIn("callout", pres)
        self.assertEqual(pres["beat_motion"]["zoom"], 0.045)
        self.assertEqual(pres["audio_events"][0]["sfx_volume"], 0.0)
        # The recorded judgment survives validation unchanged.
        self.assertEqual(validate_presentation(pres)["slow_judgment"],
                         judgment)

    def test_drop_aligned_keeps_deep_slow_even_when_fast(self):
        pres = _pres(bpm=190, climax_aligned=True,
                     beats=list(range(240, 720, 19)))
        judgment = pres["slow_judgment"]
        self.assertTrue(judgment["applied"])
        self.assertEqual(judgment["placement"], "kill")
        self.assertEqual(judgment["min_speed"], 0.45)
        self.assertIn("drop_aligned", judgment["codes"])
        self.assertIn("speed", pres)

    def test_finale_keeps_deepest_slow_at_kill(self):
        pres = _pres(is_final=True, shot=_shot(510))
        judgment = pres["slow_judgment"]
        self.assertTrue(judgment["applied"])
        self.assertEqual(judgment["placement"], "kill")
        self.assertEqual(judgment["anchor_offset_seconds"], 0.2)
        self.assertEqual(judgment["anchor_frame"], 252)
        self.assertEqual(judgment["min_speed"], 0.40)
        self.assertEqual(pres["speed"]["placement"], "kill")
        self.assertLessEqual(min(_slopes(pres["speed"]["breakpoints"])),
                             0.45)

    def test_insufficient_margin_no_slow(self):
        # 1.0s before / 1.0s after: no placement fits its entry
        # and exit, however hot the scene is.
        pres = _pres(shot=_shot(120, (60,)))
        self.assertNotIn("speed", pres)
        self.assertEqual(pres["slow_judgment"]["codes"],
                         ["insufficient_margin"])
        self.assertIn("余白不足", pres["slow_judgment"]["reason"])

    def test_quiet_and_no_kill_no_slow(self):
        quiet = _pres(tier="quiet")
        self.assertNotIn("speed", quiet)
        self.assertEqual(quiet["slow_judgment"]["codes"],
                         ["quiet_tier"])
        no_kill = build_presentation(
            {"output_start": 0, "output_end": 360,
             "anchor_output": 240,
             "events": [{"role": "assist", "output_frame": 240}]},
            {"tier": "hot", "energy": 0.9, "index": 0, "bpm": 120},
            ())
        self.assertNotIn("speed", no_kill)
        self.assertEqual(no_kill["slow_judgment"]["codes"], ["no_kill"])

    def test_medium_needs_a_fitting_element(self):
        # Plain medium, mid BPM, no beat information: not enough.
        plain = _pres(tier="medium", energy=0.5, bpm=150)
        self.assertNotIn("speed", plain)
        self.assertIn("score_below_threshold",
                      plain["slow_judgment"]["codes"])
        # Same scene on a beat at a slow-friendly BPM: fits.
        fitted = _pres(tier="medium", energy=0.5, bpm=120,
                       beats=list(range(0, 720, 30)))
        self.assertIn("speed", fitted)
        self.assertIn("beat_aligned", fitted["slow_judgment"]["codes"])
        self.assertIn("bpm_fits_slow", fitted["slow_judgment"]["codes"])

    def test_bpm_derived_from_beats_when_missing(self):
        judgment = judge_slow_motion(
            tier="hot", energy=0.9, motion=None, bpm=None,
            beat_frames=list(range(0, 720, 30)),
            kill_output_frame=240, kill_count=1,
            pre_seconds=4.0, post_seconds=2.0, min_speed=0.40)
        self.assertTrue(judgment["applied"])
        self.assertAlmostEqual(judgment["bpm"], 120.0)
        self.assertEqual(judgment["beat_offset_seconds"], 0.0)


class SlowPlacementTests(unittest.TestCase):
    def test_pre_kill_placement_for_busy_approach(self):
        pres = _pres(motion=0.8)
        judgment = pres["slow_judgment"]
        self.assertTrue(judgment["applied"])
        self.assertEqual(judgment["placement"], "pre_kill")
        self.assertEqual(judgment["anchor_offset_seconds"], -0.6)
        self.assertEqual(judgment["anchor_frame"], 240 - 36)
        # Off-kill dips are a little shallower (compensation).
        self.assertEqual(judgment["min_speed"], 0.50)
        self.assertIn("placement_pre_approach", judgment["codes"])
        self.assertIn("キル前", judgment["reason"])
        points = pres["speed"]["breakpoints"]
        self.assertEqual(pres["speed"]["placement"], "pre_kill")
        self.assertEqual(pres["speed"]["anchor_frame"], 204)
        # Minimum segment contains the anchor; the kill instant
        # itself is back at a readable speed; endpoints and the
        # kill frame stay fixed (duration / sync unchanged).
        self.assertLessEqual(_slope_at(points, 204), 0.56)
        self.assertGreaterEqual(_slope_at(points, 228), 0.65)
        self.assertGreaterEqual(_slope_at(points, 240), 0.65)
        self.assertEqual(points[0], [0, 0])
        self.assertEqual(points[-1], [360, 360])
        self.assertIn([240, 240], points)
        self.assertLessEqual(max(_slopes(points)), 1.35)
        self.assertEqual(validate_presentation(pres)["speed"],
                         pres["speed"])

    def test_post_linger_placement_for_long_tail(self):
        pres = _pres(tier="medium", energy=0.6, bpm=120,
                     shot=_shot(510))
        judgment = pres["slow_judgment"]
        self.assertTrue(judgment["applied"])
        self.assertEqual(judgment["placement"], "post_linger")
        self.assertEqual(judgment["anchor_offset_seconds"], 0.8)
        self.assertEqual(judgment["anchor_frame"], 240 + 48)
        self.assertEqual(judgment["min_speed"], 0.55)
        self.assertIn("placement_post_linger", judgment["codes"])
        self.assertIn("余韻", judgment["reason"])
        points = pres["speed"]["breakpoints"]
        self.assertLessEqual(_slope_at(points, 288), 0.61)
        # Kill instant stays readable, above the minimum.
        self.assertGreaterEqual(_slope_at(points, 228), 0.65)
        self.assertEqual(points[0], [0, 0])
        self.assertEqual(points[-1], [510, 510])
        self.assertIn([240, 240], points)
        self.assertLessEqual(max(_slopes(points)), 1.35)

    def test_downbeat_anchor_moves_placement(self):
        # Downbeat exactly at the linger anchor of a long shot.
        pres = _pres(bpm=120, shot=_shot(510),
                     beats=list(range(0, 900, 30)), downbeats=[288])
        self.assertEqual(pres["slow_judgment"]["placement"],
                         "post_linger")
        self.assertIn("placement_anchor_on_downbeat",
                      pres["slow_judgment"]["codes"])
        # Downbeat exactly at the pre-kill anchor.
        pres = _pres(bpm=120, beats=list(range(0, 720, 30)),
                     downbeats=[204])
        self.assertEqual(pres["slow_judgment"]["placement"],
                         "pre_kill")

    def test_placement_landmarks_in_profile(self):
        for offset, anchor in ((-0.6, 204), (0.2, 252), (0.8, 288)):
            points = speed_breakpoints(510, 240, 1.0, min_speed=0.5,
                                       min_offset_seconds=offset)
            self.assertIn(anchor, [p[0] for p in points], offset)
            self.assertIn([240, 240], points)
            # fix56: kill placement (offset 0.2) sits on the
            # 0.55-0.60x afterglow, quantising to ~0.583x;
            # pre/linger placements keep the judged 0.50x dip.
            self.assertLessEqual(_slope_at(points, anchor),
                                 0.62 if offset == 0.2 else 0.56)


class SlowPlanRecordingTests(unittest.TestCase):
    def _plan(self):
        def shot(index, start, roles, climax=False):
            events = [{"id": f"{index}-{j}", "role": role,
                       "output_frame": start + 240}
                      for j, role in enumerate(roles)]
            return {"shot_id": f"shot-{index + 1:03d}",
                    "output_start": start, "output_end": start + 360,
                    "anchor_event": events[-1]["id"],
                    "anchor_output": start + 240, "events": events,
                    "camera": {"scene_keyframes": []},
                    "climax_aligned": climax}
        return {
            "shots": [shot(0, 0, ["kill"]),
                      shot(1, 360, ["kill", "kill"], climax=True)],
            "beat_frames": list(range(0, 1080, 19)),
            "downbeat_frames": [600],
            "music_analysis": {"bpm": 190.0,
                               "tempo_map": [[0.0, 190.0]]},
            "climax_analysis": {"energy": [0.55] * 12 + [0.95] * 12},
            "music_section": {"mode": "AUTO"},
            "output_mode": "horizontal",
        }

    def test_judgment_recorded_in_plan_and_style(self):
        plan = self._plan()
        judgment = build_auto_judgment(plan)
        rows = judgment["shots"]
        # Shot 1: medium at BPM 190 between beats -> normal speed.
        self.assertFalse(rows[0]["slow_judgment"]["applied"])
        self.assertNotIn("speed", rows[0]["presentation"])
        # Shot 2: finale multi-kill on the drop -> deep slow.
        self.assertTrue(rows[1]["slow_judgment"]["applied"])
        self.assertEqual(rows[1]["slow_judgment"]["placement"], "kill")
        self.assertIn("speed", rows[1]["presentation"])
        for row in rows:
            self.assertEqual(row["slow_judgment"],
                             row["presentation"]["slow_judgment"])
            self.assertIn(row["slow_judgment"]["reason"],
                          row["reasons"])
        self.assertEqual(judgment["summary"]["slow_shot_count"], 1)
        self.assertIn("スロー1ショット", judgment["summary"]["text"])
        # The style (preview/production) carries it through
        # validation, placement included.
        plan["auto_judgment"] = judgment
        styles, _ = styles_for_plan(plan, BASE_STYLE,
                                    effects_auto=True)
        finale = styles["shot-002"]["presentation"]
        self.assertTrue(finale["slow_judgment"]["applied"])
        self.assertEqual(finale["speed"]["placement"], "kill")
        self.assertFalse(
            styles["shot-001"]["presentation"]["slow_judgment"]
            ["applied"])

    def test_old_plan_forms_still_validate(self):
        # No slow_judgment, speed without placement keys.
        out = validate_presentation({"speed": {
            "breakpoints": [[0, 0], [240, 240], [360, 360]],
            "kill_frame": 240}})
        self.assertEqual(out["speed"]["kill_frame"], 240)
        self.assertNotIn("slow_judgment", out)

    def test_validate_rejects_bad_slow_judgment(self):
        good = _pres()["slow_judgment"]
        for bad in (dict(good, codes=["unknown_code"]),
                    dict(good, placement=None),
                    dict(good, reason="x" * 241),
                    dict(good, applied=False),
                    dict(good, score=99)):
            with self.assertRaises(PlanError, msg=str(bad)):
                validate_presentation({"slow_judgment": bad})


if __name__ == "__main__":
    unittest.main()
