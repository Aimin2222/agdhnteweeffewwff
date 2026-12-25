"""fix217: music climax verification + audio logs.

montage_54 evidence: music section could not be proven
climactic (no peak containment / percentile / kill delta
log, program shifts unchecked), ~10s howling/crawling with
no limiter gain-reduction or per-shot chunk metrics.
Rules kept: local AI decides all presentation (program
measures, named re-question, then WARN-accept; never
chooses the section), no fade/ducking (zero-cross chunk
joins instead of a click-guard fade), BGM game+1.5-2dB
and post-record boost unchanged.
"""
import copy
import inspect
import math
import os
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _analysis():
    # 200s song, measured peak plateau 100-120s
    curve = [0.2] * 200 + [0.95] * 40 + [0.3] * 160
    return {"duration": 200.0, "bpm": 120.0,
            "energy_curve": curve,
            "beats": [i * 0.5 for i in range(400)],
            "downbeats": [i * 2.0 for i in range(100)]}


_EDIT = [{"shot_duration_seconds": 10.0,
          "pre_kill_seconds": 7.0,
          "transition_seconds": 0.0} for _ in range(4)]
_REASONS = [{"kill_index": i, "role": r, "reason": "x"}
            for i, r in enumerate(
                ["intro", "build", "climax", "outro"])]


class MusicPeakVerificationTests(unittest.TestCase):
    def test_segment_containing_peak(self):
        v = ad.music_peak_verification(
            _analysis(), 90.0, 40.0,
            interp={"climax_time": 120.0, "drop_time": 105.0},
            edit_plan=_EDIT, kill_order_reasons=_REASONS)
        self.assertTrue(v["contains_measured_peak"])
        self.assertTrue(v["contains_top_peak"])
        self.assertEqual(v["measured_peak_at_s"], 100.0)
        self.assertEqual(v["measured_peak_centre_s"], 102.5)
        self.assertGreater(v["energy_percentile"], 90.0)
        self.assertGreater(v["windows_n"], 300)
        self.assertEqual(
            v["ai_climax_vs_measured_delta_s"], 17.5)
        # climax kill: 90 + 2*10 + 7 = 117
        self.assertEqual(v["climax_kill_position"], 2)
        self.assertEqual(v["climax_kill_abs_s"], 117.0)
        self.assertEqual(
            v["climax_kill_vs_ai_climax_delta_s"], -3.0)
        self.assertEqual(
            v["climax_kill_vs_measured_delta_s"], 14.5)
        self.assertEqual(ad.music_peak_problems(v), [])
        line = ad.music_peak_log_line(v, attempt=0)
        self.assertIn("[MUSIC-PEAK]", line)
        self.assertIn("percentile=", line)
        self.assertIn("contains_top_peak=True", line)

    def test_segment_missing_all_top_peaks_requestion(self):
        v = ad.music_peak_verification(
            _analysis(), 0.0, 40.0,
            interp={"climax_time": 30.0},
            edit_plan=_EDIT, kill_order_reasons=_REASONS)
        self.assertFalse(v["contains_top_peak"])
        self.assertFalse(v["contains_measured_peak"])
        self.assertEqual(v["top_peaks_in_segment_s"], [])
        probs = ad.music_peak_problems(v)
        self.assertEqual(len(probs), 1)
        self.assertTrue(probs[0].startswith("music_peak_miss"))
        # named re-question, program never chooses section
        self.assertIn("プログラムは選ばない", probs[0])

    def test_percentile_low_even_with_peak(self):
        # 300s loud, quiet tail with one isolated peak
        # bucket at 270s; segment 260-300 contains that
        # top peak but is bottom-decile by mean energy
        curve = [0.85] * 500 + [0.1] * 100
        for i in range(540, 550):
            curve[i] = 0.95
        an = {"duration": 300.0, "energy_curve": curve}
        v = ad.music_peak_verification(an, 260.0, 40.0)
        self.assertTrue(v["contains_top_peak"])
        self.assertLess(v["energy_percentile"], 10.0)
        probs = ad.music_peak_problems(v)
        self.assertTrue(any(
            p.startswith("music_peak_percentile_low")
            for p in probs), probs)

    def test_flat_curve_never_triggers(self):
        an = {"duration": 100.0,
              "energy_curve": [0.312] * 200}
        v = ad.music_peak_verification(an, 0.0, 20.0)
        self.assertTrue(v["energy_flat"])
        self.assertFalse(v["reliable"])
        self.assertEqual(ad.music_peak_problems(v), [])

    def test_summary_finer_material(self):
        s = ad.summarize_music_analysis(_analysis())
        self.assertEqual(s["energy_peaks_at"][0], 100.0)
        self.assertEqual(
            s["energy_peak_centres_at"][0], 102.5)
        self.assertEqual(
            s["climax_candidate_centre_at"], 102.5)
        self.assertTrue(s["energy_top_windows_5s"])
        self.assertEqual(
            s["energy_top_windows_5s"][0]["centre_s"], 102.5)
        self.assertFalse(s["energy_flat"])

    def test_global_prompt_finer_and_gate_named(self):
        kills = [{"time": 100.0 + 60 * i,
                  "skillshot": False,
                  "multi_kill_count": 1,
                  "killer": "A", "victim": "B"}
                 for i in range(4)]
        prompt = ad.build_global_prompt(_analysis(), kills, {})
        self.assertIn("エネルギー(2秒ごと)", prompt)
        self.assertIn("music_peak", prompt.replace(
            "fix217検証", "music_peak"))
        self.assertIn("プログラムが区間を選ぶことはない",
                      prompt)

    def test_validate_records_shifts_and_rechecks(self):
        kills = [{"time": 100.0 + 60 * i} for i in range(4)]
        plan = ad.validate_master_plan({
            "mood": "cinematic", "music_start": 90.3,
            "music_duration": 40.0,
            "kill_order": [0, 1, 2, 3],
            "kill_order_reasons": _REASONS,
            "music_interpretation": {
                "structure": "x", "climax_time": 110.0,
                "drop_time": 105.0, "energy_arc": "x",
                "reason": "x"},
            "edit_plan": _EDIT,
            "shots": [{}] * 4, "reason": "x"},
            _analysis(), kills, {})
        self.assertIsNotNone(plan)
        shifts = plan["music_segment_shifts"]
        self.assertEqual(shifts["ai_start_s"], 90.3)
        self.assertEqual(shifts["final_start_s"],
                         plan["music_start"])
        self.assertEqual(shifts["final_duration_s"],
                         plan["music_duration"])
        for key in ("snap_shift_s", "phrase_shift_s",
                    "fill_duration_delta_s",
                    "fill_start_shift_s",
                    "total_start_shift_s"):
            self.assertIn(key, shifts)
        v = plan["music_peak_verification"]
        # verified segment is the executed (post-shift) one
        self.assertEqual(v["segment_start_s"],
                         plan["music_start"])
        self.assertTrue(v["contains_top_peak"])


def _row(**kw):
    row = {
        "tier": "medium", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 1.1,
        "camera_yaw_offset_deg": 0, "camera_pitch_deg": 42,
        "camera_track_target": "midpoint",
        "target_focus": {"killer": 0.6, "victim": 0.4},
        "target_focus_fallback": ["killer_only", "victim_only"],
        "punch_strength": 0.1, "transition_in": "fade",
        "speed_ramp_fast": 1.07, "speed_ramp_slow": 0.7,
        "skillshot_color": "gold", "skillshot_timing": "kill",
        "skillshot_emphasis": 0.6, "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16, "shake": 0.5,
        "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "edge_pop", "beat_effect": "both",
        "camera_mode": "preset", "motion_blur": "low",
        "distance_band": "mid", "pitch_band": "mid",
        "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_lens_barrel"],
        "emphasis_primary": "push_in",
        "push_in_rate_pct_per_s": 25.0,
        "push_in_duration_s": 1.5,
        "push_in_curve": "ease_in_out",
        "pull_back_after_push": True,
        "camera_base_yaw_deg": 0,
        "camera_kill_moment": {
            "primary_technique": "cam_push_in_fast",
            "intensity": "medium", "timing": "at"},
        "effect_enhance_strength": 0.5,
        "effect_enhance_window_before": 0.15,
        "effect_enhance_window_after": 0.35,
        "reason": "test",
    }
    row.update(kw)
    return row


class MusicPeakRequestionFlowTests(unittest.TestCase):
    def test_miss_requestioned_then_warn_accepted(self):
        # peak 90-110s; AI segment 10-50s misses all top
        curve = [0.25] * 240
        for i in range(240):
            if 90.0 <= i * 0.5 < 110.0:
                curve[i] = 0.95
        analysis = {"duration": 120.0, "bpm": 120.0,
                    "energy_curve": curve,
                    "beats": [i * 0.5 for i in range(240)],
                    "downbeats": [i * 2.0 for i in range(60)]}
        roles = ["intro", "build", "build", "drop",
                 "climax", "build", "build", "outro"]
        glob = {
            "mood": "cinematic", "music_start": 10.0,
            "music_duration": 38.0,
            "kill_order": list(range(8)),
            "kill_order_reasons": [
                {"kill_index": i, "role": roles[i],
                 "reason": f"position {i} reason"} for i in range(8)],
            "music_interpretation": {
                "structure": "x", "climax_time": 30.0,
                "drop_time": 25.0, "energy_arc": "x",
                "reason": "静かな区間が意図"},
            "edit_plan": [{"shot_duration_seconds": 4.75,
                           "pre_kill_seconds": 3.0,
                           "cut_on": "beat",
                           "kill_on": "downbeat",
                           "transition_in": "fade",
                           "transition_seconds": 0.0,
                           "source": "replay"}
                          for _ in range(8)],
            "output_plan": {"bgm_volume": 0.55,
                            "game_volume": 0.9,
                            "beat_pulse": 0.4, "reason": "x"},
            "total_pass_budget": 10, "reason": "x",
            "neg_profile": [],
        }
        kills = [{"time": 100.0 + 60 * i,
                  "skillshot": i % 3 == 0,
                  "multi_kill_count": 1,
                  "killer": "A", "victim": "B"}
                 for i in range(8)]
        prompts, logs = [], []
        presets = ["orbit_right", "push_in",
                   "high_crane", "orbit_left"]
        effects = ["lens_barrel", "edge_pop",
                   "afterimage", "monochrome_flash",
                   "radial_blur"]
        colors = ["gold", "cyan", "red", "violet", "orange"]

        def fake_ask(prompt, *a, **kw):
            prompts.append(prompt)
            if len(prompts) <= 2:
                return copy.deepcopy(glob)
            i = len(prompts) - 3
            return {"shots": [_row(
                camera_preset=presets[i % 4],
                viewpoint_sequence=[presets[i % 4],
                                    presets[(i + 1) % 4]],
                kill_effect=effects[i % 5],
                skillshot_color=colors[i % 5],
                speed_ramp_fast=[1.01, 1.07, 1.11, 1.03][i % 4],
                speed_ramp_slow=[0.80, 0.70, 0.58, 0.62][i % 4],
                distance_band=["close", "mid", "far"][i % 3],
                camera_distance_mult=[0.9, 1.1, 1.3][i % 3],
                pitch_band=["low", "mid", "high"][(i + 1) % 3],
                camera_pitch_deg=[30, 42, 58][(i + 1) % 3],
                height_transition=["rising", "falling",
                                   "none"][i % 3],
                tier="hot" if i == 7 else "medium",
            )]}

        with mock.patch.object(ad, "_cache_get",
                               return_value=None), \
                mock.patch.object(ad, "_cache_set"), \
                mock.patch.object(ad, "_unload_ollama"), \
                mock.patch.object(ad, "_ask_ollama",
                                  side_effect=fake_ask):
            plan = ad.ask_ai_master_plan(
                analysis, kills,
                {"ai_required": True, "ai_director": True},
                progress=logs.append)
        self.assertIsNotNone(plan, logs[-10:])
        # AI section kept verbatim (program never chooses)
        self.assertEqual(plan["music_start"], 10.0)
        # exactly one named re-question, then WARN-accept
        self.assertIn("music_peak_miss", prompts[1])
        joined = "\n".join(logs)
        self.assertIn("[MUSIC-PEAK] attempt=0", joined)
        self.assertIn(
            "[MUSIC-PEAK] WARN accept AI judgment "
            "after re-question", joined)
        self.assertIn("[MUSIC-PEAK] attempt=final", joined)
        self.assertFalse(
            plan["music_peak_verification"]
            ["contains_top_peak"])


class ChunkMetricsTests(unittest.TestCase):
    def test_gap_duty_shortest(self):
        m = oc._chunk_gap_metrics(
            [{"out_start": 0.0, "out_end": 1.0},
             {"out_start": 1.5, "out_end": 2.0}], 4.0)
        self.assertEqual(m["chunk_count"], 2)
        self.assertEqual(m["gaps_n"], 1)
        self.assertEqual(m["gap_max_ms"], 500.0)
        self.assertEqual(m["duty"], 0.375)
        self.assertEqual(m["shortest_piece_ms"], 500.0)
        self.assertEqual(m["trailing_gap_ms"], 2000.0)

    def test_single_bed_and_empty(self):
        m = oc._chunk_gap_metrics(
            [{"out_start": 0.5, "out_end": 3.5}], 4.0)
        self.assertEqual(m["chunk_count"], 1)
        self.assertEqual(m["gaps_n"], 0)
        self.assertEqual(m["duty"], 0.75)
        self.assertEqual(m["leading_gap_ms"], 500.0)
        e = oc._chunk_gap_metrics([], 4.0)
        self.assertEqual(e["duty"], 0.0)
        self.assertEqual(e["chunk_count"], 0)

    def test_overlap_union_duty(self):
        m = oc._chunk_gap_metrics(
            [{"out_start": 0.0, "out_end": 2.0},
             {"out_start": 1.0, "out_end": 3.0}], 4.0)
        self.assertEqual(m["duty"], 0.75)


def _write_sine_wav(path, rate=48000, freq=440.0,
                    amp=12000, dur=2.0, channels=2):
    frames = []
    for i in range(int(rate * dur)):
        v = int(amp * math.sin(2 * math.pi * freq * i / rate))
        frames.append(struct.pack("<" + "h" * channels,
                                  *([v] * channels)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"".join(frames))


class ZeroCrossTests(unittest.TestCase):
    def test_shift_finds_crossing_and_shrinks_step(self):
        rate = 48000
        samples = [12000 * math.sin(
            2 * math.pi * 440 * i / rate)
            for i in range(rate)]
        # cut at a waveform peak (~0.568ms + n periods)
        t = (0.25 / 440) + 100 / 440
        shift = oc._zero_cross_shift(samples, rate, t)
        self.assertLessEqual(abs(shift), 0.005)
        self.assertNotEqual(shift, 0.0)
        i_old = int(round(t * rate))
        i_new = int(round((t + shift) * rate))
        step_old = max(abs(samples[i_old - 1]),
                       abs(samples[i_old]))
        step_new = max(abs(samples[i_new - 1]),
                       abs(samples[i_new]))
        self.assertLess(step_new, step_old * 0.2)

    def test_no_crossing_no_shift(self):
        self.assertEqual(
            oc._zero_cross_shift([100] * 1000, 48000, 0.01),
            0.0)

    def test_apply_joins_preserves_anchor_gap_no_fade(self):
        with tempfile.TemporaryDirectory() as td:
            seg = Path(td) / "seg.wav"
            _write_sine_wav(seg)
            windows = [
                {"kind": "bed_1x", "anchor_kind": "onset",
                 "anchor_src": 0.5, "anchor_out": 0.5,
                 "src_start": 0.0, "src_end": 1.000568,
                 "out_start": 0.0, "out_end": 1.000568,
                 "fade_in": 0.0, "fade_out": 0.0},
                {"kind": "bed_1x", "anchor_kind": "kill",
                 "anchor_src": 1.5, "anchor_out": 1.8,
                 "src_start": 1.000568, "src_end": 2.0,
                 "out_start": 1.300568, "out_end": 2.3,
                 "fade_in": 0.0, "fade_out": 0.0},
            ]
            out, diag = oc._apply_zero_cross_chunk_joins(
                windows, str(seg), 4.0)
            self.assertEqual(diag["joins_n"], 1)
            self.assertEqual(diag["adjusted_n"], 1)
            self.assertLessEqual(
                diag["max_abs_shift_ms"], 5.0)
            # shared bound, gap and anchor offsets unchanged
            self.assertEqual(out[0]["src_end"],
                             out[1]["src_start"])
            self.assertAlmostEqual(
                out[1]["out_start"] - out[0]["out_end"],
                0.3, places=6)
            self.assertAlmostEqual(
                out[1]["anchor_out"] - out[1]["anchor_src"],
                0.3, places=6)
            self.assertEqual(out[1]["anchor_src"], 1.5)
            self.assertTrue(all(
                not w["fade_in"] and not w["fade_out"]
                for w in out))
            graph = oc._anchored_window_graph(out, 4.0)
            self.assertNotIn("afade", graph)
            self.assertIn("atrim=start=0.000000", graph)

    def test_non_shared_and_unreadable_untouched(self):
        windows = [
            {"src_start": 0.0, "src_end": 1.0,
             "out_start": 0.0, "out_end": 1.0},
            {"src_start": 1.2, "src_end": 2.0,
             "out_start": 1.2, "out_end": 2.0},
        ]
        out, diag = oc._apply_zero_cross_chunk_joins(
            windows, "/nonexistent/seg.wav", 4.0)
        self.assertEqual(out[0]["src_end"], 1.0)
        self.assertEqual(diag["adjusted_n"], 0)


class LimiterProxyTests(unittest.TestCase):
    def test_ceiling_hits_and_gr_proxy(self):
        s = oc._limiter_proxy_stats([0.9] * 100,
                                    [0.2] * 100)
        self.assertEqual(s["samples_n"], 100)
        self.assertEqual(
            s["ceiling_hit_pct"]["0.891"], 100.0)
        self.assertEqual(
            s["ceiling_hit_pct"]["0.841"], 100.0)
        self.assertAlmostEqual(
            s["gain_reduction_proxy_max_db"], 2.33,
            places=2)
        self.assertGreater(
            s["gain_reduction_proxy_mean_hit_db"], 0.0)
        self.assertAlmostEqual(s["pre_peak_dbfs"], 0.83,
                               places=2)

    def test_quiet_mix_no_hits(self):
        s = oc._limiter_proxy_stats([0.1] * 100,
                                    [0.1] * 50)
        self.assertEqual(s["samples_n"], 100)
        self.assertEqual(
            s["ceiling_hit_pct"]["0.841"], 0.0)
        self.assertEqual(
            s["gain_reduction_proxy_max_db"], 0.0)

    def test_decode_and_proxy_integration(self):
        with tempfile.TemporaryDirectory() as td:
            bgm = Path(td) / "bgm.wav"
            game = Path(td) / "game.wav"
            _write_sine_wav(bgm, amp=20000, dur=1.0)
            _write_sine_wav(game, amp=20000, dur=1.0)
            a = oc._decode_audio_f32(str(bgm), 0.0, 1.0, 1.0)
            b = oc._decode_audio_f32(str(game), 0.0, 1.0, 1.0)
            self.assertIsNotNone(a)
            self.assertIsNotNone(b)
            s = oc._limiter_proxy_stats(a, b)
            self.assertGreater(
                s["ceiling_hit_pct"]["0.841"], 0.0)

    def test_mix_source_logs_limiter_no_fade_added(self):
        src = inspect.getsource(oc._mix_bgm_with_game_audio)
        self.assertIn("[LIMITER] fix217", src)
        self.assertIn("alimiter=limit=0.891", src)
        self.assertIn("alimiter=limit=0.841", src)
        self.assertIn("final_true_peak_dbtp", src)


class DirectionRecordTests(unittest.TestCase):
    def test_verification_in_direction_record(self):
        plan = {"shots": [], "ai_master": {
            "music_peak_verification": {"percentile": 1},
            "music_segment_shifts": {"snap_shift_s": 0.1}}}
        rec = oc.build_direction_record(
            plan, {}, {"start": 0.0}, {}, {}, {})
        self.assertEqual(
            rec["music_peak_verification"],
            {"percentile": 1})
        self.assertEqual(
            rec["music_segment_shifts"],
            {"snap_shift_s": 0.1})


if __name__ == "__main__":
    unittest.main()
