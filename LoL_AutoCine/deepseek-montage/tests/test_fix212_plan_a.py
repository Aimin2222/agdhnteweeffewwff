"""fix212 plan A (Aimin approved 2026-12-24 20:30 JST).

montage_50 ear verdict: slow/crawling audio = intermittent
chunks from the fix211 40ms edge cap; square frame
centre-back = featherless ROI fx; same scene 3 times.
Plan A: kill/onset anchors only, natural flow, no
boundary crossfade, feather=40 default on all ROI fx,
scene repeat >=3 = named re-question then WARN-accept.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _bed(speed, split=None):
    if split is None:
        os.environ.pop("MONTAGE_GAME_AUDIO_SPLIT", None)
    else:
        os.environ["MONTAGE_GAME_AUDIO_SPLIT"] = split
    try:
        shot = {"start": 0.0, "end": 4.0, "anchor_time": 2.0}
        anchors = [
            {"t": 0.5, "boundary": 0.3, "kind": "onset"},
            {"t": 3.0, "boundary": 2.8, "kind": "onset"}]
        return oc._game_audio_bed_window(
            shot, 4.0, 4.0 / speed,
            [{"start": 0.0, "end": 4.0, "speed": speed}],
            anchors=anchors)
    finally:
        os.environ.pop("MONTAGE_GAME_AUDIO_SPLIT", None)


class TestAudioPlanA(unittest.TestCase):
    def test_no_recursive_splitting_by_default(self):
        for speed in (0.3, 0.55, 0.7, 0.85):
            windows, info = _bed(speed)
            # 2 onsets + kill = 3 anchor chunks only
            self.assertEqual(len(windows), 3, speed)
            self.assertEqual(
                info["drift"]["chunk_count"], 3, speed)
            self.assertLessEqual(
                info["drift"]["gaps_n"], 2, speed)

    def test_gaps_per_s_collapses_vs_split(self):
        _, before = _bed(0.55, split="1")
        _, after = _bed(0.55)
        self.assertGreater(
            before["drift"]["gaps_per_s"], 10.0)
        self.assertLess(after["drift"]["gaps_per_s"], 1.0)
        self.assertGreater(
            after["drift"]["shortest_piece_ms"],
            before["drift"]["shortest_piece_ms"] * 10)

    def test_kill_anchor_exact_and_no_fades(self):
        windows, info = _bed(0.55)
        kill = [w for w in windows
                if w.get("anchor_kind") == "kill"]
        self.assertTrue(kill)
        self.assertAlmostEqual(
            kill[0]["anchor_out"], 2.0 / 0.55, places=2)
        self.assertEqual(info["drift"]["kill_ms"], 0.0)
        self.assertTrue(all(
            not w.get("fade_in") and not w.get("fade_out")
            for w in windows))

    def test_duty_unchanged_by_plan_a(self):
        # duty is mathematically v either way; only the
        # intermittency changes.
        for speed in (0.55, 0.85):
            _, before = _bed(speed, split="1")
            _, after = _bed(speed)
            self.assertAlmostEqual(
                before["drift"]["duty"],
                after["drift"]["duty"], places=2)

    def test_split_env_restores_fix211(self):
        windows, info = _bed(0.55, split="1")
        self.assertGreater(len(windows), 50)
        self.assertLessEqual(
            info["drift"]["chunk_edge_max_abs_ms"], 40.0)

    def test_metrics_keys_present(self):
        _, info = _bed(0.7)
        for key in ("chunk_count", "gaps_n", "gaps_per_s",
                    "gap_max_ms", "shortest_piece_ms",
                    "duty", "chunk_edge_max_abs_ms",
                    "kill_ms"):
            self.assertIn(key, info["drift"])


class TestFeatherAllRoi(unittest.TestCase):
    def test_roi_graph_default_feather40(self):
        g = oc._roi_graph("t", (730, 324, 460, 474),
                          "gblur=sigma=9", 1.0, 1.0)
        self.assertIn("/40,0,1", g)

    def test_selective_graph_default_feather40(self):
        g = oc._selective_graph("t", (730, 324, 460, 474),
                                "gblur=sigma=9", 1.0, 1.0)
        self.assertIn("/40,0,1", g)

    def test_all_roi_techniques_feathered(self):
        shot = {"ai_techniques": [
            "fx_depth_blur", "fx_speed_lines",
            "fx_skill_aura", "fx_skill_outline",
            "fx_pixel_dissolve", "fx_ground_ripple",
            "fx_mosaic_character"]}
        graphs = oc._technique127_filters(shot, 2.0)
        self.assertEqual(len(graphs), 7)
        for g in graphs:
            self.assertIn("/40,0,1", g)

    def test_reticle_kept_as_designed(self):
        # keep/remove undecided by Aimin; technique stays
        # available, not silently removed from catalog.
        shot = {"ai_techniques": ["fx_target_lock_reticle"]}
        graphs = oc._technique127_filters(shot, 2.0)
        self.assertEqual(len(graphs), 1)
        self.assertIn("drawbox", graphs[0])


KILLS = [{"time": 100.0}, {"time": 102.0},
         {"time": 104.0}, {"time": 200.0}]


def _plan(**kw):
    plan = {"kill_order": [0, 1, 2, 3],
            "edit_plan": [
                {"shot_duration_seconds": 5.5,
                 "pre_kill_seconds": 4.0}] * 4}
    plan.update(kw)
    return plan


class TestSceneRepeat(unittest.TestCase):
    def test_triple_detected(self):
        m = ad.scene_repeat_metrics(_plan(), KILLS)
        self.assertEqual(m["max_appearances"], 3)
        self.assertAlmostEqual(m["overlap3_s"], 1.5)
        probs = ad.scene_repeat_problems(_plan(), KILLS)
        self.assertEqual(len(probs), 1)
        self.assertTrue(probs[0].startswith("scene_repeat3"))

    def test_grouping_resolves(self):
        plan = _plan(shot_groups=[
            {"kill_positions": [0, 1, 2]}])
        m = ad.scene_repeat_metrics(plan, KILLS)
        self.assertEqual(m["max_appearances"], 1)
        self.assertEqual(
            ad.scene_repeat_problems(plan, KILLS), [])

    def test_short_windows_resolve(self):
        plan = _plan(edit_plan=[
            {"shot_duration_seconds": 3.2,
             "pre_kill_seconds": 2.0}] * 4)
        self.assertEqual(
            ad.scene_repeat_problems(plan, KILLS), [])

    def test_material_names_triple(self):
        mat = ad.scene_repeat_material(KILLS)
        self.assertIn("[0,1,2]", mat)
        self.assertIn("3回", mat)

    def test_far_kills_no_material(self):
        kills = [{"time": 0.0}, {"time": 60.0},
                 {"time": 120.0}]
        self.assertEqual(
            ad.scene_repeat_material(kills), "なし")


if __name__ == "__main__":
    unittest.main()
