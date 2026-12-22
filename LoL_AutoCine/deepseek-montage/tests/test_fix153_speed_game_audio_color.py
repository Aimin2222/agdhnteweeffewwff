"""fix153: game-audio mix bug, deadline/gate inference
caps, render/game-track caches, deferred intermediate
mix, prompt trim, janetto colour-base (soft) + cinema
bars kept.

montage_33 evidence: game track built 9/10 but
present=false (audio-only wav checked with the video
probe), final BGM-only corr 0.9976; ai_master 893s
(27 logged + 6 gate calls), shots 835s, xfade 276s.
"""
import copy
import inspect
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc

FFMPEG = oc.FFMPEG if Path(str(oc.FFMPEG)).exists() \
    else shutil.which("ffmpeg")
FFPROBE = oc.FFPROBE if Path(str(oc.FFPROBE)).exists() \
    else shutil.which("ffprobe")


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-v", "error", *args],
                   check=True, timeout=120)


def _band_mean_db(path, freq):
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(path),
         "-map", "0:a", "-af",
         f"bandpass=f={freq}:width_type=o:width=1,"
         "volumedetect", "-vn", "-f", "null", "-"],
        capture_output=True, text=True, timeout=120)
    m = re.findall(r"mean_volume:\s*(-?[0-9.]+) dB",
                   proc.stderr or "")
    return float(m[-1]) if m else None


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg required")
class GameAudioProbeAndMix(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fix153-"))
        _ffmpeg("-f", "lavfi", "-i",
                "color=c=blue:s=320x240:r=30:d=3",
                "-an", "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                str(self.tmp / "video_only.mp4"))
        _ffmpeg("-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000:d=3",
                "-c:a", "pcm_s16le",
                str(self.tmp / "bgm.wav"))
        _ffmpeg("-f", "lavfi", "-i",
                "sine=frequency=1320:sample_rate=48000:d=3",
                "-af", "volume=0.5", "-c:a", "pcm_s16le",
                str(self.tmp / "game.wav"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_audio_only_wav_probe(self):
        # The montage_33 bug: video probe cannot see wav.
        self.assertFalse(
            oc._has_audio(self.tmp / "game.wav"))
        self.assertTrue(
            oc._has_audio_stream(self.tmp / "game.wav"))
        self.assertFalse(oc._has_audio_stream(
            self.tmp / "video_only.mp4"))
        self.assertFalse(oc._has_audio_stream(
            self.tmp / "missing.wav"))
        self.assertFalse(oc._has_audio_stream(None))

    def test_mix_present_true_and_game_in_output(self):
        logs = []
        out = oc._mix_bgm_with_game_audio(
            self.tmp / "video_only.mp4",
            self.tmp / "bgm.wav", self.tmp / "out.mp4",
            {"bgm_volume": 0.5, "game_volume": 0.8,
             "fade_in_seconds": 0.1,
             "fade_out_seconds": 0.3},
            {"start": 0, "duration": 3},
            progress=logs.append,
            game_track=self.tmp / "game.wav")
        self.assertTrue(any(
            "[GAME_AUDIO] present=true" in l for l in logs),
            logs)
        self.assertTrue(oc._has_audio_stream(out))
        # Game tone (1320Hz) must actually be in output:
        # compare against a BGM-only control mix.
        oc._mix_bgm_with_game_audio(
            self.tmp / "video_only.mp4",
            self.tmp / "bgm.wav",
            self.tmp / "out_bgm_only.mp4",
            {"bgm_volume": 0.5, "game_volume": 0.8,
             "fade_in_seconds": 0.1,
             "fade_out_seconds": 0.3},
            {"start": 0, "duration": 3},
            progress=lambda m: None, game_track=None)
        game_db = _band_mean_db(out, 1320)
        ctrl_db = _band_mean_db(
            self.tmp / "out_bgm_only.mp4", 1320)
        self.assertIsNotNone(game_db)
        self.assertIsNotNone(ctrl_db)
        self.assertGreater(game_db - ctrl_db, 10.0,
                           (game_db, ctrl_db))

    def test_game_track_cache_reuse(self):
        seg = self.tmp / "seg.wav"
        shutil.copyfile(self.tmp / "game.wav", seg)
        shots = [{"game_audio": {
            "mode": "process_loopback",
            "segment_source": str(seg)}}]
        rendered = [("x.mp4", 3.0)]
        cache = {}
        with mock.patch.object(
                oc, "_build_game_audio_track",
                wraps=oc._build_game_audio_track) as build:
            p1, d1 = oc._build_game_audio_track_cached(
                cache, shots, rendered, [],
                self.tmp / "track_r0.wav",
                progress=lambda m: None)
            p2, d2 = oc._build_game_audio_track_cached(
                cache, shots, rendered, [],
                self.tmp / "track_r1.wav",
                progress=lambda m: None)
        self.assertEqual(build.call_count, 1)
        self.assertEqual(p1, p2)
        self.assertEqual(d1["shots_with_audio"], 1)
        # Changed duration -> different key -> rebuild.
        with mock.patch.object(
                oc, "_build_game_audio_track",
                wraps=oc._build_game_audio_track) as build:
            oc._build_game_audio_track_cached(
                cache, shots, [("x.mp4", 2.0)], [],
                self.tmp / "track_r2.wav",
                progress=lambda m: None)
        self.assertEqual(build.call_count, 1)


class DeadlineSplit(unittest.TestCase):
    def test_split(self):
        structural, deadline = ad.split_deadline_problems([
            "shot-010:slow_usage_deadline:slow=2<3,remaining=0",
            "shot-010:fx_min:climax_finale_needs_fx",
            "shot-009:camera_preset_concentration:"
            "orbit_rightx6>5",
            "shot-009:dominant_color_plan_mismatch:plan=mono",
            "shot-008:viewpoint_combo_consecutive4:a->b",
        ])
        self.assertEqual(len(deadline), 3)
        self.assertEqual(len(structural), 2)

    def test_slow_at_target_not_named(self):
        # montage_33: slow=3<3 remaining=0 was named.
        prev = ([{"speed_ramp_slow": 0.6}] * 3
                + [{"speed_ramp_slow": 0.85}] * 6)
        probs = ad.diversity_deadline_problems(
            prev, {"speed_ramp_slow": 0.85}, 9, 10,
            skillshot_count=0)
        self.assertFalse(any("slow_usage" in p
                             for p in probs), probs)
        prev2 = ([{"speed_ramp_slow": 0.6}] * 2
                 + [{"speed_ramp_slow": 0.85}] * 7)
        probs2 = ad.diversity_deadline_problems(
            prev2, {"speed_ramp_slow": 0.85}, 9, 10,
            skillshot_count=0)
        self.assertTrue(any("slow_usage_deadline:slow=2<3"
                            in p for p in probs2), probs2)

    def test_choose_best_prefers_deadline_clean(self):
        cands = [
            {"attempt": 0, "violation_score": 0,
             "ranking_score": -5, "raw_count": 0,
             "deadline_problem_count": 2},
            {"attempt": 1, "violation_score": 9,
             "ranking_score": 9, "raw_count": 1,
             "deadline_problem_count": 0},
        ]
        self.assertEqual(
            ad.choose_best_candidate(cands)["attempt"], 1)

    def test_gate_dedup_plan(self):
        gate = ["camera_preset_max=orbit_rightx6>5",
                "slow_usage=2<3"]
        rounds, dims = ad.camera_gate_requestion_plan(
            gate, {"camera_preset", "slow"})
        self.assertEqual(rounds, 0)
        rounds, dims = ad.camera_gate_requestion_plan(
            gate, {"camera_preset"})
        self.assertEqual(rounds, 1)
        self.assertEqual(
            ad.camera_gate_requestion_plan([], set())[0], 0)


def _row(**kw):
    row = {
        "tier": "medium", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 1.1,
        "camera_yaw_offset_deg": 0, "camera_pitch_deg": 42,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.6, "victim": 0.4},
        "target_focus_fallback": ["killer_only",
                                  "victim_only"],
        "punch_strength": 0.1, "transition_in": "fade",
        "speed_ramp_fast": 1.07, "speed_ramp_slow": 0.7,
        "skillshot_color": "gold", "skillshot_timing": "kill",
        "skillshot_emphasis": 0.6, "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16,
        "shake": 0.5, "flash_brightness": 0.15,
        "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "edge_pop", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "mid", "pitch_band": "mid",
        "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_lens_barrel"],
        "reason": "test",
    }
    row.update(kw)
    return row


class DeadlineAttemptCapSynthetic(unittest.TestCase):
    def test_monotonous_plan_caps_and_gate_skips(self):
        n = 4
        roles = ["intro", "climax", "build", "outro"]
        colours = ["gold", "cyan", "red", "violet"]
        global_plan = {
            "mood": "cinematic", "music_start": 10.0,
            "music_duration": 20.0,
            "kill_order": list(range(n)),
            "kill_order_reasons": [
                {"kill_index": i, "role": roles[i],
                 "reason": f"位置{i}の演出理由"} for i in range(n)],
            "music_interpretation": {
                "structure": "x", "climax_time": 20.0,
                "drop_time": 15.0, "energy_arc": "x",
                "reason": "x"},
            "edit_plan": [{
                "shot_duration_seconds": 5.0,
                "pre_kill_seconds": 3.0, "cut_on": "beat",
                "kill_on": "downbeat",
                "transition_in": "fade",
                "transition_seconds": 0.1,
                "source": "replay"} for _ in range(n)],
            "output_plan": {
                "fade_in_seconds": 0.5,
                "fade_out_seconds": 1.0, "bgm_volume": 0.55,
                "game_volume": 0.9, "beat_pulse": 0.4,
                "sfx_ducking": "medium", "reason": "x"},
            "total_pass_budget": n + 2, "reason": "x",
            "neg_profile": [],
            "dominant_color_plan": colours,
            "finale_style": "pull_back_fade",
            "base_grade": {"lut": "warm",
                           "dominant_family": ["gold", "red"],
                           "reason": "warm base"},
        }
        rows = [_row(
            camera_preset="orbit_right",
            viewpoint_sequence=["wide_establish", "push_in"],
            techniques=["push_in_cam", "fx_lens_barrel"],
            kill_effect="lens_barrel",
            skillshot_color="cyan", speed_ramp_slow=0.85,
            dominant_color=colours[i],
            tier="hot" if i == n - 1 else "medium")
            for i in range(n)]
        queue = [global_plan] + [
            {"shots": [copy.deepcopy(rows[min(i // 2, 3)])]}
            for i in range(24)]
        kills = [{"time": 100.0 + 60 * i,
                  "skillshot": i % 3 == 0,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"} for i in range(n)]
        analysis = {
            "duration": 120.0, "bpm": 120.0,
            "energy_curve": [0.4] * 240,
            "beats": [round(i * 0.5, 3) for i in range(240)],
            "downbeats": [round(i * 2.0, 3)
                          for i in range(60)]}
        logs = []

        def fake_ask(prompt, *args, **kwargs):
            return queue.pop(0)

        with mock.patch.object(ad, "_cache_get",
                               return_value=None), \
                mock.patch.object(ad, "_cache_set"), \
                mock.patch.object(ad, "_unload_ollama"), \
                mock.patch.object(ad, "_ask_ollama",
                                  side_effect=fake_ask) as ask:
            plan = ad.ask_ai_master_plan(
                analysis, kills,
                {"ai_required": True, "ai_director": True},
                progress=logs.append)
        # Monotony never stops completion (AI judgment).
        self.assertIsNotNone(plan, logs[-10:])
        # 1 global + at most 2 attempts/shot; gate skipped
        # (same dimensions already re-questioned).
        self.assertLessEqual(ask.call_count, 1 + 2 * n)
        self.assertTrue(any("[DEADLINE-CANDIDATE]" in l
                            for l in logs))
        self.assertTrue(any(
            "[CAMERA-GATE] skip re-question" in l
            for l in logs), logs)
        self.assertTrue(any("[COLOR_BASE]" in l
                            for l in logs))
        self.assertEqual(plan.get("base_grade", {})
                         .get("lut"), "warm")


class RenderCache(unittest.TestCase):
    def test_revert_reuses_round1_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="fix153rc-"))
        try:
            f1 = tmp / "shot5_r0.mp4"
            f2 = tmp / "shot5_r1.mp4"
            f1.write_bytes(b"a")
            f2.write_bytes(b"b")
            cache = {}
            cfg = {}
            shot_a = {"render_source": "src.webm",
                      "ai_techniques": ["col_cool_blue"]}
            shot_b = {"render_source": "src.webm",
                      "ai_techniques": ["fx_depth_blur"]}
            oc._render_cache_store(
                cache, 4, shot_a, cfg, str(f1), 5.2)
            oc._render_cache_store(
                cache, 4, shot_b, cfg, str(f2), 5.2)
            # Revert to round-1 techniques: round-1 file.
            hit = oc._render_cache_lookup(
                cache, 4, shot_a, cfg)
            self.assertEqual(hit, (str(f1), 5.2))
            # Different source never reuses stale pixels.
            shot_c = dict(shot_a, render_source="other.webm")
            self.assertIsNone(oc._render_cache_lookup(
                cache, 4, shot_c, cfg))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_deferred_mix_wiring(self):
        src = inspect.getsource(oc.render_final_mp4)
        self.assertIn("_finalize_pending_mix", src)
        self.assertIn("_render_cache_lookup", src)
        self.assertIn("_build_game_audio_track_cached", src)
        # xfade/grade still every round (critic visual).
        self.assertIn("_xfade_chain(", src)


class ColourBase(unittest.TestCase):
    def test_m33_shape_flagged_soft(self):
        luts = (["sun"] * 5 + ["greencut"] * 3
                + ["warm"] * 2)
        doms = ["orange", "red", "violet", "cyan", "gold",
                "red", "teal", "violet", "orange", "mono"]
        rows = [{"ai_direction": {
            "ai_lut": luts[i], "ai_dominant_color": doms[i],
            "ai_cinema_bar_fraction": 0.06}}
            for i in range(10)]
        m = ad.color_base_metrics(rows, None, doms)
        self.assertTrue(m["scatter_soft"])
        self.assertEqual(m["lut_counts"],
                         {"sun": 5, "greencut": 3, "warm": 2})
        self.assertEqual(m["dominant_unique"], 7)

    def test_base_plus_accent_not_flagged(self):
        doms = ["cyan", "teal", "cyan", "teal", "red",
                "cyan", "teal", "gold", "cyan", "teal"]
        rows = [{"lut": "greencut", "dominant_color": c,
                 "cinema_bar_fraction": 0.06} for c in doms]
        m = ad.color_base_metrics(
            rows, {"lut": "greencut",
                   "dominant_family": ["cyan", "teal"]})
        self.assertFalse(m["scatter_soft"], m)
        self.assertEqual(m["base_lut_ratio"], 1.0)
        self.assertEqual(m["cinema_bar_mean"], 0.06)
        # Dominant gates unchanged: this plan passes them.
        self.assertEqual(
            ad.dominant_color_gate_problems(doms), [])

    def test_prompts_carry_base_grade_free_hue(self):
        kills = [{"time": 100.0 + 60 * i, "skillshot": True,
                  "multi_kill_count": 1, "killer": "A",
                  "victim": "B"} for i in range(4)]
        analysis = {"duration": 120.0, "bpm": 120.0,
                    "energy_curve": [0.4] * 240,
                    "beats": [i * 0.5 for i in range(240)],
                    "downbeats": [i * 2.0 for i in range(60)]}
        gp = ad.build_global_prompt(analysis, kills, {})
        self.assertIn("base_grade", gp)
        self.assertIn("土台の色味自体はAI自由", gp)
        self.assertIn("土色系に寄せる必要なし", gp)
        self.assertIn("差し色はclimax/hot/finaleだけ", gp)
        shot_prompt = ad.build_shot_prompt(
            {"kill_order": [0, 1, 2, 3], "mood": "x",
             "edit_plan": [{}] * 4, "neg_profile": [],
             "dominant_color_plan":
                 ["cyan", "teal", "cyan", "red"],
             "base_grade": {"lut": "sun",
                            "dominant_family": ["gold"]}},
            kills, 0, [], analysis=analysis,
            progress=lambda m: None)
        self.assertIn("色ベース", shot_prompt)
        self.assertIn("base_lut=sun", shot_prompt)
        self.assertIn("シネマ枠はおしゃれさのため通常維持",
                      shot_prompt)
        # Catalog/accel guidance kept after prompt trim.
        self.assertIn("技術カタログ活用", shot_prompt)
        self.assertIn("spd_ramp_up", shot_prompt)
        self.assertIn("未使用優先id", shot_prompt)


if __name__ == "__main__":
    unittest.main()
