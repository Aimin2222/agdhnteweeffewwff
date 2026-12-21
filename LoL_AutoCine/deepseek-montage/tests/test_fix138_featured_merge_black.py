import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc


class FeaturedCatalog(unittest.TestCase):
    def test_35_layers(self):
        f, layers = ad.featured_techniques([], set(), "climax", 2, 0.9)
        self.assertEqual(len(f), 35)
        from collections import Counter
        self.assertEqual(Counter(layers.values()),
                         {"core": 12, "unused": 10,
                          "variety": 8, "wildcard": 5})

    def test_all_164_selectable(self):
        t = ad.featured_catalog_text([], set(), "mid", 0, 0.5)
        for tid in ad.VALID_TECHNIQUES:
            self.assertIn(tid, t)

    def test_banned_not_featured(self):
        banned = ad.neg_banned_techniques(["neg_no_extra_fx"])
        f, _ = ad.featured_techniques([], banned, "mid", 0, 0.5)
        self.assertFalse(set(f) & banned)
        self.assertEqual(len(f), 35)

    def test_rotation_differs(self):
        a, _ = ad.featured_techniques([], set(), "mid", 0, 0.5)
        b, _ = ad.featured_techniques([], set(), "mid", 3, 0.5)
        self.assertNotEqual(set(a), set(b))

    def test_few_shot_rotates(self):
        self.assertNotEqual(ad.neg_few_shot(0), ad.neg_few_shot(1))

    def test_shot_prompt_budget(self):
        kills = [{"time": t, "skillshot": True,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"}
                 for t in (88, 1318, 1395, 1416, 1708, 610,
                           1865, 1305, 1578)]
        edit = [{"shot_duration_seconds": 7.5,
                 "pre_kill_seconds": 3.7, "cut_on": "beat",
                 "kill_on": "downbeat", "transition_in": "cut",
                 "transition_seconds": 0.0,
                 "source": "recording",
                 "group_kill_positions": [i],
                 "group_emphasis_positions": [i],
                 "dominant_color": "cyan"} for i in range(9)]
        gp = {"kill_order": [0, 3, 4, 5, 7, 1, 8, 2, 6],
              "mood": "cinematic", "edit_plan": edit,
              "neg_profile": list(ad.NEG_TECHNIQUES),
              "finale_style": "pull_back_fade",
              "music_start": 22.9, "music_duration": 50}
        analysis = {"duration": 90, "bpm": 200,
                    "beats": [i * 0.3 for i in range(300)],
                    "downbeats": [i * 1.2 for i in range(75)],
                    "energy_curve": [0.97] * 180}
        prev = []
        for i in range(9):
            p = ad.build_shot_prompt(gp, kills, i, prev,
                                     analysis=analysis)
            self.assertLessEqual(ad.estimate_tokens(p), 5000,
                                 f"shot{i + 1}")
            prev.append({
                "camera_preset": "orbit_right",
                "viewpoint_sequence": ["wide_establish",
                                       "push_in"],
                "kill_effect": "none",
                "skillshot_color": "cyan", "tier": "quiet",
                "beat_effect": "none",
                "camera_distance_mult": 1.2,
                "skillshot_emphasis": 0.3,
                "speed_ramp_fast": 1.05,
                "speed_ramp_slow": 0.85,
                "distance_band": "far", "pitch_band": "mid",
                "techniques": ["wide_establish",
                               "col_cool_blue",
                               "saturation_boost",
                               "speed_ramp_slow"]})


class GroupFeasibility(unittest.TestCase):
    def result(self, groups):
        return {"kill_order": [0, 1, 2, 3],
                "shot_groups": [
                    {"kill_positions": g,
                     "emphasis_positions": [g[-1]]}
                    for g in groups]}

    def test_far_apart_infeasible(self):
        kills = [{"time": t} for t in (100, 400, 410, 900)]
        probs = ad.group_feasibility_problems(
            self.result([[0, 1], [2, 3]]), kills)
        self.assertEqual(len(probs), 2)

    def test_same_fight_ok(self):
        kills = [{"time": t} for t in (100, 112, 400, 900)]
        self.assertEqual(ad.group_feasibility_problems(
            self.result([[0, 1], [2], [3]]), kills), [])

    def test_split_only_infeasible(self):
        kills = [{"time": t} for t in (100, 112, 400, 900)]
        out, actions = ad.split_infeasible_groups(
            self.result([[0, 1], [2, 3]]), kills)
        self.assertEqual(
            [g["kill_positions"] for g in out["shot_groups"]],
            [[0, 1], [2], [3]])
        self.assertEqual(len(actions), 1)


class NegFlashBloom(unittest.TestCase):
    def test_conflict_named(self):
        row = {"techniques": [], "flash_brightness": 0.09,
               "bloom_opacity": 0.12, "kill_effect": "none"}
        probs = ad.neg_conflicts(row, ["neg_no_flash"])
        self.assertIn("neg_conflict:neg_no_flash+"
                      "flash_brightness", probs)
        self.assertIn("neg_conflict:neg_no_flash+"
                      "bloom_opacity", probs)

    def test_reconcile_zeroes(self):
        row = {"techniques": [], "flash_brightness": 0.09,
               "bloom_opacity": 0.12, "kill_effect": "none"}
        fixed, actions = ad.reconcile_neg_conflicts(
            row, ["neg_no_extra_fx"])
        self.assertEqual(fixed["flash_brightness"], 0)
        self.assertEqual(fixed["bloom_opacity"], 0)


class RenderRetryBlack(unittest.TestCase):
    def test_cpu_safe_enc(self):
        args = oc._enc_args(cfg={"_force_cpu_render": True})
        self.assertIn("libx264", args)

    def test_worker_retries_cpu(self):
        calls = []

        def fake_base(shot, src, cfg, out, fps, dur, audio):
            calls.append(bool(cfg.get("_force_cpu_render")))
            if not cfg.get("_force_cpu_render"):
                raise RuntimeError("ffmpeg 3221225477")
            Path(out).write_bytes(b"x")

        orig = (oc._render_shot_base,
                oc._apply_speed_ramp_per_segment,
                oc._probe_video_info)
        oc._render_shot_base = fake_base
        oc._apply_speed_ramp_per_segment = \
            lambda *a, **k: None
        oc._probe_video_info = lambda p: {"duration": 5.0}
        try:
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                r = oc._render_one_shot_worker(
                    {"shot_id": "shot-001",
                     "output_start": 0, "output_end": 5},
                    0, "src.mp4", {}, td, 60, 5.0, False)
        finally:
            (oc._render_shot_base,
             oc._apply_speed_ramp_per_segment,
             oc._probe_video_info) = orig
        self.assertEqual(calls, [False, True])
        self.assertIsNone(r[4])

    def test_black_shot_ids(self):
        orig = oc._black_segments
        oc._black_segments = lambda p: [(0.0, 5.55),
                                        (32.0, 43.1)]
        try:
            shots = [
                {"shot_id": "shot-001", "output_start": 0,
                 "output_end": 5.56},
                {"shot_id": "shot-002", "output_start": 5.56,
                 "output_end": 11.1},
                {"shot_id": "shot-007", "output_start": 32.9,
                 "output_end": 38.5}]
            self.assertEqual(
                oc._black_shot_ids("x.mp4", shots),
                ["shot-001", "shot-007"])
        finally:
            oc._black_segments = orig

    def test_execution_metrics(self):
        events = [{"time": 100.0, "type": "kill"},
                  {"time": 112.0, "type": "kill"}]
        music = {"duration": 22.0, "beats_in": [],
                 "downbeats_in": [], "energy_curve": [0.5]}
        edit = [{"shot_duration_seconds": 11.0,
                 "pre_kill_seconds": 4.0,
                 "group_kill_positions": [0, 1],
                 "group_emphasis_positions": [1]},
                {"shot_duration_seconds": 11.0,
                 "pre_kill_seconds": 4.0,
                 "group_kill_positions": [0, 1],
                 "group_emphasis_positions": [1]}]
        plan = oc.plan_shots(events, music, {},
                             selected_kills=events,
                             edit_plan=edit)
        self.assertEqual(
            plan["execution_metrics"]["shot_count"], 1)
        self.assertEqual(
            plan["execution_metrics"]["merged_groups"], 1)


if __name__ == "__main__":
    unittest.main()
