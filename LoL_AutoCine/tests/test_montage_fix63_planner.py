"""fix63 planner/music: 25-30s target first, scene_scope
auto/kill/kill_assist (GUI default auto), standard pre 1.5 /
post 1.2, 8s chaining, climax want estimate replaced by the
target-duration selection, highest-energy section fallback.
Synthetic data only."""
import unittest

from montage_studio.climax import (
    ClimaxResult, choose_music_section, estimate_want_seconds)
from montage_studio.desktop import project_from_fields
from montage_studio.dor_flow import DorFlow
from montage_studio.planner import (
    CHAIN_GAP_SECONDS, FPS, STANDARD_POST_SECONDS,
    STANDARD_PRE_SECONDS, TARGET_DURATION_SECONDS, Impact,
    PlanError, Preferences, Sync, candidate_impacts,
    estimate_group_seconds, group_impacts, importance_lengths,
    make_plan, select_groups_for_target, split_long_groups,
    target_shot_seconds)
from montage_studio.replay_flow import ReplayFlow


def impacts(specs):
    """specs: [(seconds, role), ...] -> [Impact]"""
    return [Impact(f"e{i}", float(t), int(round(t * FPS)), role)
            for i, (t, role) in enumerate(specs)]


def kills_every(start, count, step=60.0):
    return [(start + i * step, "kill") for i in range(count)]


class StandardLengthsTests(unittest.TestCase):
    def test_constants_and_preference_defaults(self):
        self.assertEqual(TARGET_DURATION_SECONDS, (25.0, 30.0))
        self.assertEqual(STANDARD_PRE_SECONDS, 2.0)
        self.assertEqual(STANDARD_POST_SECONDS, 1.5)
        self.assertEqual(CHAIN_GAP_SECONDS, 8.0)
        prefs = Preferences()
        self.assertEqual((prefs.pre, prefs.post,
                          prefs.group_gap), (2.0, 1.5, 8.0))

    def test_importance_lengths_standard_single_kill(self):
        prefs = Preferences()
        self.assertEqual(importance_lengths(["kill"], prefs),
                         (2.0, 1.5))
        self.assertEqual(
            importance_lengths(["kill"], prefs, is_finale=True),
            (2.0, 1.5))
        pre, post = importance_lengths(["kill", "kill"], prefs)
        self.assertAlmostEqual(pre, 2.0 * 1.15)
        self.assertAlmostEqual(post, 1.5 * 1.15)
        pre, post = importance_lengths(["assist"], prefs)
        self.assertAlmostEqual(pre, 2.0 * 0.8)
        self.assertAlmostEqual(post, 1.5 * 0.8)

    def test_target_shot_seconds_standard(self):
        for index in range(4):
            single = target_shot_seconds(["kill"], index=index)
            self.assertTrue(3.2 <= single <= 3.8, single)
            assist = target_shot_seconds(["assist"], index=index)
            self.assertTrue(2.6 <= assist <= 3.0, assist)
        self.assertAlmostEqual(
            target_shot_seconds(["kill"], is_finale=True),
            3.5, delta=0.11)


class SceneScopeTests(unittest.TestCase):
    def test_legacy_default_is_kill_only(self):
        # Preferences() alone keeps pre-fix63 behaviour; the
        # GUI supplies scene_scope="auto" as its default.
        self.assertEqual(
            Preferences().effective_scene_scope, "kill")
        self.assertEqual(
            Preferences(include_assists=True)
            .effective_scene_scope, "kill_assist")

    def test_explicit_scope_wins_over_legacy_boolean(self):
        self.assertEqual(
            Preferences(scene_scope="auto",
                        include_assists=False)
            .effective_scene_scope, "auto")
        self.assertEqual(
            Preferences(scene_scope="kill",
                        include_assists=True)
            .effective_scene_scope, "kill")
        with self.assertRaises(PlanError):
            Preferences(scene_scope="everything")

    def test_candidate_filter_by_scope(self):
        events = impacts([(10, "kill"), (30, "assist"),
                          (50, "death")])
        kill = candidate_impacts(
            events, Preferences(scene_scope="kill"))
        self.assertEqual([e.role for e in kill], ["kill"])
        for scope in ("auto", "kill_assist"):
            got = candidate_impacts(
                events, Preferences(scene_scope=scope))
            self.assertEqual([e.role for e in got],
                             ["kill", "assist"], scope)
        with_death = candidate_impacts(
            events, Preferences(scene_scope="kill_assist",
                                include_deaths=True))
        self.assertEqual(len(with_death), 3)

    def test_gui_project_from_fields_carries_scope(self):
        base = {"input_mode": "recording_only",
                "recording": "r.mp4", "music": "m.mp3",
                "aliases": "PlayerA", "music_start": "0"}
        auto = project_from_fields({**base,
                                    "scene_scope": "auto"})
        self.assertEqual(
            auto["preferences"]["scene_scope"], "auto")
        # auto is NOT legacy include_assists (planner decides).
        self.assertFalse(auto["preferences"]["include_assists"])
        both = project_from_fields(
            {**base, "scene_scope": "kill_assist"})
        self.assertTrue(both["preferences"]["include_assists"])
        legacy = project_from_fields(
            {**base, "include_assists": True})
        self.assertNotIn("scene_scope", legacy["preferences"])
        self.assertTrue(legacy["preferences"]["include_assists"])
        with self.assertRaises(ValueError):
            project_from_fields({**base, "scene_scope": "all"})

    def test_flows_list_assists_in_auto(self):
        for flow in (DorFlow(), ReplayFlow()):
            flow.set_scene_scope("auto")
            self.assertEqual(flow.scene_scope, "auto")
            self.assertTrue(flow.include_assists)
            flow.set_scene_scope("kill")
            self.assertFalse(flow.include_assists)
            flow.set_include_assists(True)
            self.assertEqual(flow.scene_scope, "kill_assist")
            with self.assertRaises(PlanError):
                flow.set_scene_scope("everything")


class ChainingTests(unittest.TestCase):
    def test_eight_second_chain_is_one_scene(self):
        events = impacts([(0, "kill"), (7.9, "kill"),
                          (15.8, "kill"), (40, "kill")])
        groups = group_impacts(events, CHAIN_GAP_SECONDS)
        self.assertEqual([len(g) for g in groups], [3, 1])

    def test_gap_over_eight_seconds_splits(self):
        events = impacts([(0, "kill"), (8.1, "kill")])
        groups = group_impacts(events, CHAIN_GAP_SECONDS)
        self.assertEqual(len(groups), 2)

    def test_long_chain_split_under_shot_cap(self):
        events = impacts([(i * 7.0, "kill") for i in range(8)])
        groups, caps = split_long_groups(
            group_impacts(events, CHAIN_GAP_SECONDS),
            Preferences())
        self.assertGreater(len(groups), 1)
        self.assertEqual(sum(len(g) for g in groups), 8)
        for group in groups:
            span = (group[-1].video_frame
                    - group[0].video_frame) / FPS
            self.assertLessEqual(span, 12.0)
        self.assertTrue(caps)

    def test_estimate_group_seconds_units(self):
        prefs = Preferences()
        single = impacts([(10, "kill")])
        assist = impacts([(10, "assist")])
        double = impacts([(10, "kill"), (15, "kill")])
        self.assertEqual(estimate_group_seconds(single, prefs),
                         3.4)
        self.assertEqual(estimate_group_seconds(assist, prefs),
                         2.8)
        self.assertEqual(estimate_group_seconds(double, prefs),
                         8.2)
        self.assertEqual(
            estimate_group_seconds(single, prefs,
                                   is_finale=True), 3.5)


def groups_of(specs, prefs):
    candidates = candidate_impacts(impacts(specs), prefs)
    groups, _caps = split_long_groups(
        group_impacts(candidates, prefs.group_gap), prefs)
    return groups


class SelectForTargetTests(unittest.TestCase):
    def test_auto_fills_short_kill_list_with_assists(self):
        specs = kills_every(100, 4)
        # Assist scenes stay >8s from every kill so each is
        # its own group (chained kill+assist groups are
        # covered by the grouping tests).
        specs += [(120 + 30 * i, "assist") for i in range(12)]
        specs.sort()
        prefs = Preferences(scene_scope="auto")
        groups = groups_of(specs, prefs)
        selected, record = select_groups_for_target(groups, prefs)
        self.assertEqual(record["scope"], "auto")
        self.assertGreater(record["assist_groups_added"], 0)
        self.assertTrue(25.0 <= record["estimated_seconds"]
                        <= 30.0, record)
        # Every kill group is kept, selection chronological.
        kill_idx = [i for i, g in enumerate(groups)
                    if any(e.role == "kill" for e in g)]
        self.assertTrue(set(kill_idx) <= set(selected))
        self.assertEqual(selected, sorted(selected))

    def test_auto_drops_surplus_kills_keeps_finale(self):
        prefs = Preferences(scene_scope="auto")
        groups = groups_of(kills_every(100, 20), prefs)
        selected, record = select_groups_for_target(groups, prefs)
        self.assertGreater(record["dropped_groups"], 0)
        self.assertEqual(record["assist_groups_added"], 0)
        self.assertLessEqual(record["estimated_seconds"], 30.0)
        self.assertIn(len(groups) - 1, selected)  # finale kept
        self.assertEqual(selected, sorted(selected))

    def test_auto_enough_kills_adds_no_assists(self):
        specs = kills_every(100, 8)  # fix72 longer shots
        specs += [(130 + 60 * i, "assist") for i in range(5)]
        specs.sort()
        prefs = Preferences(scene_scope="auto")
        groups = groups_of(specs, prefs)
        selected, record = select_groups_for_target(groups, prefs)
        self.assertEqual(record["assist_groups_added"], 0)
        self.assertEqual(record["dropped_groups"], 0)
        self.assertTrue(all(
            any(e.role == "kill" for e in groups[i])
            for i in selected))

    def test_auto_short_music_narrows_target(self):
        prefs = Preferences(scene_scope="auto")
        groups = groups_of(kills_every(100, 20), prefs)
        _sel, record = select_groups_for_target(
            groups, prefs, music_seconds=15.0)
        self.assertEqual(record["target_seconds"], [15.0, 15.0])
        self.assertLessEqual(record["estimated_seconds"], 15.0)

    def test_explicit_scopes_adopt_everything(self):
        specs = kills_every(100, 3) + [(130, "assist"),
                                       (190, "assist")]
        specs.sort()
        for scope in ("kill", "kill_assist"):
            prefs = Preferences(scene_scope=scope)
            groups = groups_of(specs, prefs)
            selected, record = select_groups_for_target(
                groups, prefs)
            self.assertEqual(selected, list(range(len(groups))),
                             scope)
            self.assertEqual(record["dropped_groups"], 0)
            self.assertEqual(record["assist_groups_added"], 0)

    def test_auto_unreachable_target_reports_reason(self):
        prefs = Preferences(scene_scope="auto")
        groups = groups_of(kills_every(100, 2), prefs)
        selected, record = select_groups_for_target(groups, prefs)
        self.assertEqual(len(selected), 2)
        self.assertIn("届きません", record["reason"])


class MakePlanIntegrationTests(unittest.TestCase):
    def plan(self, specs, prefs, music_seconds=60.0):
        events = impacts(specs)
        sync = Sync(0, 0, 3600, 3600)
        beats = [i * 0.5 for i in range(int(music_seconds * 2))]
        return make_plan(events, sync, 3600 * FPS, beats,
                         int(music_seconds * FPS),
                         preferences=prefs)

    def test_auto_plan_fills_with_assists_near_target(self):
        specs = kills_every(100, 4)
        # Assist scenes stay >8s from every kill so each is
        # its own group (chained kill+assist groups are
        # covered by the grouping tests).
        specs += [(120 + 30 * i, "assist") for i in range(12)]
        specs.sort()
        plan = self.plan(specs, Preferences(scene_scope="auto"))
        record = plan["scene_selection"]
        self.assertEqual(record["scope"], "auto")
        self.assertGreater(record["assist_groups_added"], 0)
        roles = [e["role"] for s in plan["shots"]
                 for e in s["events"]]
        self.assertIn("assist", roles)
        self.assertEqual(roles.count("kill"), 4)
        duration = plan["duration_frames"] / FPS
        self.assertTrue(18.0 <= duration <= 33.0, duration)

    def test_kill_only_plan_has_no_assists(self):
        specs = kills_every(100, 4) + [(130, "assist"),
                                       (190, "assist")]
        specs.sort()
        plan = self.plan(specs, Preferences(scene_scope="kill"))
        roles = [e["role"] for s in plan["shots"]
                 for e in s["events"]]
        self.assertNotIn("assist", roles)
        self.assertEqual(plan["scene_selection"]["scope"], "kill")

    def test_chained_kills_one_shot(self):
        plan = self.plan([(100, "kill"), (105, "kill"),
                          (200, "kill")],
                         Preferences(scene_scope="kill"))
        counts = [sum(1 for e in s["events"]
                      if e["role"] == "kill")
                  for s in plan["shots"]]
        self.assertEqual(counts, [2, 1])

    def test_standard_shot_length_near_2p7(self):
        plan = self.plan(kills_every(100, 6),
                         Preferences(scene_scope="kill"))
        lengths = [(s["output_end"] - s["output_start"]) / FPS
                   for s in plan["shots"]]
        for length in lengths[:-1]:
            self.assertTrue(1.8 <= length <= 3.6, lengths)


class WantEstimateTests(unittest.TestCase):
    def test_want_is_target_sized_not_match_span(self):
        # Kills span 300s of match time; the wanted section is
        # the montage length (~25-30s in auto), not minutes.
        specs = kills_every(100, 4)
        # Assist scenes stay >8s from every kill so each is
        # its own group (chained kill+assist groups are
        # covered by the grouping tests).
        specs += [(120 + 30 * i, "assist") for i in range(12)]
        specs.sort()
        want = estimate_want_seconds(
            impacts(specs), Preferences(scene_scope="auto"),
            600.0)
        self.assertTrue(25.0 <= want <= 33.0, want)

    def test_want_explicit_kill_only_counts_kills(self):
        want = estimate_want_seconds(
            impacts(kills_every(100, 4)),
            Preferences(scene_scope="kill"), 600.0)
        # 3 x 2.6 + finale 3.0 + 2.0 slack.
        self.assertAlmostEqual(want, 15.7)

    def test_want_single_and_chained(self):
        self.assertAlmostEqual(
            estimate_want_seconds(impacts([(100, "kill")]),
                                  Preferences(), 600.0), 5.5)
        chained = impacts([(100, "kill"), (105, "kill")])
        self.assertAlmostEqual(
            estimate_want_seconds(chained, Preferences(), 600.0),
            10.5)  # finale span 5 + 3.5 + 2.0 slack

    def test_want_clamps_and_no_candidates(self):
        want = estimate_want_seconds(
            impacts(kills_every(100, 4)),
            Preferences(scene_scope="kill"), 8.0)
        self.assertAlmostEqual(want, 8.0)
        with self.assertRaises(PlanError):
            estimate_want_seconds(
                impacts([(100, "assist")]),
                Preferences(scene_scope="kill"), 600.0)


class EnergySectionTests(unittest.TestCase):
    def test_no_climax_picks_highest_energy_window(self):
        energy = [0.1] * 360  # 180s at 0.5s bins
        for i in range(200, 260):  # loud 100-130s
            energy[i] = 0.9
        start, duration = choose_music_section(
            180.0, ClimaxResult(method="NO_CLEAR_CLIMAX"), 30.0,
            energy=energy)
        self.assertAlmostEqual(start, 100.0, delta=1.0)
        self.assertAlmostEqual(duration, 30.0)

    def test_flat_energy_keeps_head(self):
        start, _d = choose_music_section(
            180.0, None, 30.0, energy=[0.5] * 360)
        self.assertEqual(start, 0.0)

    def test_invalid_energy_falls_back_to_head(self):
        for energy in (None, [], [float("nan")] * 10, "loud"):
            start, duration = choose_music_section(
                180.0, None, 30.0, energy=energy)
            self.assertEqual((start, duration), (0.0, 30.0),
                             energy)

    def test_clear_climax_beats_energy_window(self):
        energy = [0.1] * 360
        for i in range(200, 260):
            energy[i] = 0.9
        clear = ClimaxResult(method="ENERGY_RISE_PLATEAU",
                             drop_time=60.0, climax_start=61.0,
                             climax_end=90.0)
        start, duration = choose_music_section(
            180.0, clear, 40.0, energy=energy)
        self.assertAlmostEqual(start, 60.0 - 0.75 * 40.0)
        self.assertAlmostEqual(duration, 40.0)


if __name__ == "__main__":
    unittest.main()
