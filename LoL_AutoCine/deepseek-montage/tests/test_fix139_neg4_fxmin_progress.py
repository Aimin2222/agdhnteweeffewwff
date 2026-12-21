import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc


class Neg4(unittest.TestCase):
    def test_profile_max_4(self):
        self.assertEqual(ad.NEG_PROFILE_MAX, 4)
        _ids, probs = ad.normalize_neg_list(
            list(ad.NEG_TECHNIQUES), ad.NEG_PROFILE_MAX,
            "neg_profile")
        self.assertTrue(any("too_many" in p for p in probs))

    def test_extra_fx_caps_stacking_not_all_fx(self):
        row = {"techniques": ["fx_chromatic_burst"],
               "kill_effect": "zoom_punch",
               "flash_brightness": 0.1, "bloom_opacity": 0.1}
        self.assertEqual(
            ad.neg_conflicts(row, ["neg_no_extra_fx"]), [])
        row2 = {"techniques": ["fx_chromatic_burst",
                                "fx_edge_pop"]}
        probs = ad.neg_conflicts(row2, ["neg_no_extra_fx"])
        self.assertEqual(len(probs), 1)
        fixed, _acts = ad.reconcile_neg_conflicts(
            row2, ["neg_no_extra_fx"])
        self.assertEqual(
            ad.neg_conflicts(fixed, ["neg_no_extra_fx"]), [])
        self.assertEqual(
            [t for t in fixed["techniques"]
             if t.startswith("fx_")],
            ["fx_chromatic_burst"])

    def test_extra_fx_bans_no_catalog_id(self):
        self.assertEqual(
            ad.neg_banned_techniques(["neg_no_extra_fx"]),
            set())

    def test_no_flash_only_flash_class(self):
        row = {"techniques": ["fx_chromatic_burst"],
               "kill_effect": "zoom_punch"}
        self.assertEqual(
            ad.neg_conflicts(row, ["neg_no_flash"]), [])
        row["kill_effect"] = "bloom_burst"
        self.assertTrue(
            ad.neg_conflicts(row, ["neg_no_flash"]))

    def test_global_prompt_example_max4(self):
        kills = [{"time": 100 + i * 100, "skillshot": False,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"} for i in range(9)]
        analysis = {"duration": 90, "bpm": 200,
                    "beats": [i * 0.3 for i in range(300)],
                    "downbeats": [i * 1.2 for i in range(75)],
                    "energy_curve": [0.9] * 180}
        prompt = ad.build_global_prompt(analysis, kills, {})
        self.assertIn("最大4個", prompt)
        self.assertNotIn("最大8個", prompt)


class FxMin(unittest.TestCase):
    def test_climax_needs_fx(self):
        row = {"techniques": ["wide_establish"],
               "kill_effect": "none"}
        self.assertIsNotNone(
            ad.fx_min_problem(row, role="climax"))
        self.assertIsNone(
            ad.fx_min_problem(row, role="build"))
        row["techniques"].append("fx_edge_pop")
        self.assertIsNone(
            ad.fx_min_problem(row, role="climax"))

    def test_skill_glow_alone_not_enough(self):
        row = {"techniques": ["skill_glow"],
               "kill_effect": "none"}
        self.assertIsNotNone(
            ad.fx_min_problem(row, is_finale=True))
        row["kill_effect"] = "zoom_punch"
        self.assertIsNone(
            ad.fx_min_problem(row, is_finale=True))


class GroupAllocated(unittest.TestCase):
    def _result(self, durs):
        return {
            "kill_order": [0, 1],
            "shot_groups": [
                {"kill_positions": [0, 1],
                 "emphasis_positions": [1]}],
            "edit_plan": [
                {"shot_duration_seconds": d} for d in durs],
        }

    def test_underallocated_group_named(self):
        kills = [{"time": 1399.0}, {"time": 1419.0}]
        probs = ad.group_feasibility_problems(
            self._result([7.5, 7.5]), kills)
        self.assertTrue(any("allocated" in p for p in probs))

    def test_allocated_group_feasible(self):
        kills = [{"time": 1399.0}, {"time": 1419.0}]
        probs = ad.group_feasibility_problems(
            self._result([12.0, 12.0]), kills)
        self.assertEqual(probs, [])


class ExecutionLog(unittest.TestCase):
    def test_execution_via_progress(self):
        lines = []
        events = [{"time": 100.0, "type": "kill",
                   "skillshot": False,
                   "multi_kill_count": 1}]
        music = {"duration": 30.0,
                 "beats_in": [i * 0.3 for i in range(100)],
                 "downbeats_in": [i * 1.2 for i in range(25)],
                 "climax_t": 24.0, "energy_curve": [0.9] * 60}
        oc.plan_shots(events, music, {},
                      progress=lines.append)
        self.assertTrue(any("[EXECUTION]" in l
                            for l in lines))

    def test_catalog_select_via_progress(self):
        lines = []
        ad.featured_catalog_text(
            [], set(), "climax", 0, 0.9,
            progress=lines.append)
        self.assertTrue(any("[CATALOG_SELECT]" in l
                            for l in lines))


class ProgressTracker(unittest.TestCase):
    def test_weights_and_minutes(self):
        try:
            from montage_studio import one_click_ui as ui
        except Exception as exc:  # Qt missing locally
            self.skipTest(f"Qt unavailable: {exc}")
        self.assertEqual(
            sum(w for _k, w in ui.STAGE_WEIGHTS), 110.0)
        self.assertEqual(ui.format_minutes(2533), "42.2分")
        tr = ui.ProgressTracker()
        tr.start(0.0)
        tr.feed("Extracting replay events...")
        p1 = tr.percent()
        tr.feed("[AI-MASTER] shot-005 attempt0")
        p2 = tr.percent()
        tr.feed("[RENDER] round 1/2")
        tr.feed("shot 9/9 (5.56s)")
        p3 = tr.percent()
        tr.feed("[CRITIC] evaluating")
        tr.feed("[RENDER] round 2/2")
        tr.feed("shot 5/9 (5.56s)")
        p4 = tr.percent()
        self.assertTrue(0 < p1 < p2 < p3 < p4 < 100)
        tr.finish()
        self.assertEqual(tr.percent(), 100.0)
        self.assertIn("100.0%", tr.label(2533.0))
        self.assertIn("42.2分", tr.label(2533.0))


if __name__ == "__main__":
    unittest.main()
