"""fix101: AI interprets music analysis and decides the edit
plan (cut length / beat placement / transitions / source) and
output composition; program executes.  Janetto/lolnam measured
criteria + reference frame library feed AI judgment and critic."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import ai_director, janetto_refs, janetto_style
from montage_studio import one_click

ANALYSIS = {
    "duration": 90.0, "bpm": 120.0, "engine": "beat_this",
    "beats": [0.5 * i for i in range(181)],
    "downbeats": [2.0 * i for i in range(46)],
    "energy_curve": [0.3] * 100 + [0.9] * 40 + [0.4] * 40,
}
KILLS = [{"time": 100.0 + 100 * i, "type": "kill",
          "skillshot": i == 3, "multi_kill_count": 2 if i == 4 else 1,
          "killer": "Aimin", "victim": f"V{i}"} for i in range(6)]
CFG = {"target_duration_seconds": (20.0, 40.0),
       "pre_kill_seconds": 4.0, "post_kill_seconds": 1.2,
       "ai_director": True}
MASTER_RAW = {
    "mood": "cinematic", "music_start": 52.0,
    "music_duration": 26.0, "kill_order": [0, 1, 2, 3, 4],
    "music_interpretation": {
        "structure": "静かな導入から52秒でドロップ",
        "climax_time": 60.0, "drop_time": 52.0,
        "energy_arc": "低→高→余韻", "reason": "解析から"},
    "edit_plan": [
        {"shot_duration_seconds": 6.0, "pre_kill_seconds": 4.5,
         "cut_on": "downbeat", "kill_on": "downbeat",
         "transition_in": "fade", "transition_seconds": 0.10,
         "source": "recording"},
        {"shot_duration_seconds": 4.0, "pre_kill_seconds": 3.0,
         "cut_on": "beat", "kill_on": "beat",
         "transition_in": "wipeleft", "transition_seconds": 9.0,
         "source": "replay"},
        {"shot_duration_seconds": 5.0, "pre_kill_seconds": 4.0,
         "cut_on": "energy_peak", "kill_on": "free",
         "source": "auto"},
        {"shot_duration_seconds": 5.0, "pre_kill_seconds": 4.0,
         "cut_on": "free", "kill_on": "downbeat",
         "source": "replay"},
        {"shot_duration_seconds": 6.0, "pre_kill_seconds": 4.0,
         "cut_on": "downbeat", "kill_on": "downbeat",
         "transition_in": "fadeblack", "source": "replay"},
    ],
    "output_plan": {"fade_in_seconds": 0.8,
                    "fade_out_seconds": 1.8,
                    "bgm_volume": 0.65, "game_volume": 0.70,
                    "beat_pulse": 0.8, "reason": "余韻重視"},
    "shots": [{"tier": "medium"}] * 5,
    "reason": "構成",
}


class MusicInterpretationTests(unittest.TestCase):
    def test_summary_gives_ai_measured_facts(self):
        summary = ai_director.summarize_music_analysis(ANALYSIS)
        self.assertEqual(summary["bpm"], 120.0)
        self.assertEqual(summary["beat_period_s"], 0.5)
        self.assertTrue(summary["downbeats_at"])
        self.assertTrue(summary["energy_peaks_at"])
        self.assertIsNotNone(summary["climax_candidate_at"])

    def test_prompt_asks_interpretation_edit_output(self):
        prompt = ai_director.build_master_prompt(
            ANALYSIS, KILLS, CFG)
        for field in ("music_interpretation", "edit_plan",
                      "output_plan", "shot_duration_seconds",
                      "cut_on", "kill_on", "bgm_volume",
                      "音楽解析の解釈", "解析要約",
                      "1戦闘ワンカット", "占有率",
                      "主人公だけのアップ禁止"):
            self.assertIn(field, prompt)

    def test_validate_clamps_edit_output(self):
        plan = ai_director.validate_master_plan(
            MASTER_RAW, ANALYSIS, KILLS, CFG)
        self.assertEqual(
            plan["music_interpretation"]["climax_time"], 60.0)
        self.assertEqual(len(plan["edit_plan"]), 5)
        # transition clamped to Aimin 0.15s rule
        self.assertEqual(
            plan["edit_plan"][1]["transition_seconds"], 0.15)
        self.assertEqual(plan["output_plan"]["fade_out_seconds"],
                         1.8)
        self.assertEqual(plan["output_plan"]["bgm_volume"], 0.65)

    def test_missing_edit_plan_stays_usable(self):
        raw = dict(MASTER_RAW)
        raw.pop("edit_plan"); raw.pop("output_plan")
        raw.pop("music_interpretation")
        plan = ai_director.validate_master_plan(
            raw, ANALYSIS, KILLS, CFG)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["edit_plan"], [])
        self.assertIsNone(plan["output_plan"])


class EditExecutionTests(unittest.TestCase):
    def test_plan_shots_executes_ai_durations_and_beats(self):
        plan = ai_director.validate_master_plan(
            MASTER_RAW, ANALYSIS, KILLS, CFG)
        segment = one_click.build_music_segment(
            ANALYSIS, plan["music_start"], plan["music_duration"])
        selected = [KILLS[i] for i in plan["kill_order"]]
        shot_plan = one_click.plan_shots(
            KILLS, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=selected, edit_plan=plan["edit_plan"])
        shots = shot_plan["shots"]
        durs = [round(s["output_end"] - s["output_start"], 2)
                for s in shots]
        self.assertEqual(durs, [6.0, 4.0, 5.0, 5.0, 6.0])
        # kill of shot1 lands on a downbeat (segment-relative)
        kill_out = shots[0]["output_start"] + (
            shots[0]["kill_time"] - shots[0]["start"])
        self.assertAlmostEqual(kill_out % 2.0, 0.0, places=2)
        self.assertEqual(shots[0]["ai_source"], "recording")
        self.assertEqual(shots[1]["ai_transition_seconds"], 0.15)

    def test_apply_master_stores_output_plan(self):
        plan = ai_director.validate_master_plan(
            MASTER_RAW, ANALYSIS, KILLS, CFG)
        segment = one_click.build_music_segment(ANALYSIS, 52.0, 26.0)
        shot_plan = one_click.plan_shots(
            KILLS, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=[KILLS[i] for i in plan["kill_order"]],
            edit_plan=plan["edit_plan"])
        shot_plan = ai_director.apply_master_shots(shot_plan, plan)
        self.assertEqual(
            shot_plan["ai_output_plan"]["beat_pulse"], 0.8)
        self.assertEqual(
            shot_plan["ai_master"]["music_interpretation"]
            ["drop_time"], 52.0)
        self.assertEqual(shot_plan["shots"][4]["ai_transition"],
                         "fadeblack")

    def test_xfade_uses_ai_transition_per_boundary(self):
        captured = {}

        def fake_run(cmd, *_a, **_k):
            captured["cmd"] = cmd

        with mock.patch.object(one_click, "_run", fake_run), \
                mock.patch.object(
                    one_click, "_probe_video_info",
                    return_value={"width": 1920, "height": 1080,
                                  "fps": 60, "duration": 8.9}):
            one_click._xfade_chain(
                [("a.mp4", 3.0), ("b.mp4", 3.0), ("c.mp4", 3.0)],
                "out.mp4", 0.15, transition="dip_finale",
                has_audio=False,
                transitions=[("wipeleft", 0.10),
                             ("fadeblack", 0.15)])
        fc = captured["cmd"][
            captured["cmd"].index("-filter_complex") + 1]
        self.assertIn("xfade=transition=wipeleft:duration=0.100", fc)
        self.assertIn("xfade=transition=fadeblack:duration=0.150", fc)

    def test_beat_pulse_strength_scales(self):
        weak = one_click._beat_params([0.0, 0.5, 1.0], strength=0.0)
        strong = one_click._beat_params([0.0, 0.5, 1.0], strength=1.0)
        self.assertIn("0.0000*", weak["brightness_expr"])
        self.assertIn("0.0440*", strong["brightness_expr"])

    def test_direction_record_includes_edit_output(self):
        plan = ai_director.validate_master_plan(
            MASTER_RAW, ANALYSIS, KILLS, CFG)
        segment = one_click.build_music_segment(ANALYSIS, 52.0, 26.0)
        shot_plan = one_click.plan_shots(
            KILLS, segment, dict(one_click.DEFAULT_CONFIG),
            selected_kills=[KILLS[i] for i in plan["kill_order"]],
            edit_plan=plan["edit_plan"])
        shot_plan = ai_director.apply_master_shots(shot_plan, plan)
        record = one_click.build_direction_record(
            shot_plan, plan, segment,
            {"replayonly": "montage_6_replayonly.mp4"}, {}, CFG)
        self.assertEqual(
            record["music_interpretation"]["climax_time"], 60.0)
        self.assertEqual(len(record["edit_plan"]), 5)
        self.assertEqual(record["output_plan"]["game_volume"], 0.70)


class ReferenceLibraryTests(unittest.TestCase):
    def test_critic_criteria_are_measured_janetto(self):
        prompt = janetto_style.build_critic_prompt(
            {"ai_tier": "hot", "skillshot": True},
            ["kill"], n_refs=2)
        for text in ("occupancy", "4-8%", "10-22%",
                     "one fight one cut", "Warm(Fog)"):
            self.assertIn(text, prompt)
        compact = janetto_style.build_critic_prompt(
            {}, ["kill"], n_refs=2, compact=True)
        self.assertIn("reference frames", compact)

    def test_image_frames_build_library(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            refs = root / "janetto_refs"
            lib = root / "janetto_ref_library"
            refs.mkdir()
            # minimal JPEG header bytes; copy fallback path
            (refs / "finale_001.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            (refs / "skillshot_001.jpg").write_bytes(
                b"\xff\xd8\xff\xd9")
            with mock.patch.object(janetto_refs, "REF_DIR", refs), \
                    mock.patch.object(janetto_refs, "LIB_DIR", lib), \
                    mock.patch.object(
                        janetto_refs, "_extract_frame",
                        lambda *a, **k: None):
                st = janetto_refs.ensure_library()
                self.assertTrue(st["ready"])
                self.assertEqual(st["categories"]["finale"], 1)
                self.assertEqual(st["categories"]["skillshot"], 1)
                paths = janetto_refs.load_reference_paths(
                    "finale", limit=2)
                self.assertEqual(len(paths), 1)


if __name__ == "__main__":
    unittest.main()


class Fix101bTests(unittest.TestCase):
    def test_multiangle_never_recording_zero(self):
        shots = [{"shot_id": f"s{i}", "skillshot": True,
                  "multi_kill": True, "is_finale": i == 3}
                 for i in range(4)]
        decisions = [one_click._multiangle_use_replay(shots, i)
                     for i in range(4)]
        self.assertEqual(decisions, [False, True, True, True])
        shots2 = [{"shot_id": f"s{i}"} for i in range(3)]
        self.assertEqual(
            [one_click._multiangle_use_replay(shots2, i)
             for i in range(3)], [False, False, True])

    def test_purple_guards(self):
        self.assertEqual(
            one_click.DEFAULT_CONFIG["kill_ca_shift"], 0)
        self.assertLessEqual(
            one_click.DEFAULT_CONFIG["skillshot_saturation"], 1.30)
        import inspect
        src = inspect.getsource(one_click._render_shot_base)
        self.assertIn("colorbalance=", src)
        self.assertIn("bm=-0.05", src)

    def test_critic_prompt_no_example_scores(self):
        compact = janetto_style.build_critic_prompt(
            {"ai_tier": "hot"}, ["kill"], compact=True)
        self.assertNotIn('"vividness":4', compact)
        self.assertIn("3-panel", compact)
        self.assertIn("do not", compact)

    def test_music_mismatch_detected(self):
        plan = ai_director.validate_master_plan(
            {**MASTER_RAW, "music_start": 0.0,
             "music_duration": 23.4}, ANALYSIS, KILLS, CFG)
        self.assertIsNotNone(ai_director._music_mismatch(plan))
        ok = ai_director.validate_master_plan(
            MASTER_RAW, ANALYSIS, KILLS, CFG)
        self.assertIsNone(ai_director._music_mismatch(ok))
