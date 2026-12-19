"""fix112: all-kills split inference, temporal caps, beat grid."""
import unittest
from unittest import mock

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _shot(**kw):
    s = {"tier": "hot", "lut": "sun", "camera_preset": "orbit_right",
         "camera_distance_mult": 1.2, "camera_yaw_offset_deg": 0,
         "camera_pitch_deg": 44, "camera_track_target": "midpoint",
         "target_focus": {"killer": 0.6, "victim": 0.4},
         "target_focus_fallback": "killer_only", "punch_strength": 0.1,
         "transition_in": "fade", "speed_ramp_slow": 0.6,
         "speed_ramp_fast": 1.08, "skillshot_color": "gold",
         "skillshot_emphasis": 0.7, "saturation": 1.08,
         "contrast": 1.08, "bloom_opacity": 0.16, "shake": 0.8,
         "flash_brightness": 0.15, "cinema_bar_fraction": 0.06,
         "viewpoint_sequence": ["wide_establish", "push_in"],
         "kill_effect": "flash", "beat_effect": "both",
         "camera_mode": "preset", "motion_blur": "low"}
    s.update(kw)
    return s


def _global(n=13, dur=58.5):
    return {
        "mood": "cinematic", "music_start": 10.0,
        "music_duration": dur, "kill_order": list(range(n)),
        "music_interpretation": {"structure": "x",
                                 "climax_time": 50.0,
                                 "drop_time": 45.0,
                                 "energy_arc": "x", "reason": "x"},
        "edit_plan": [{"shot_duration_seconds": dur / n,
                       "pre_kill_seconds": 3.4, "cut_on": "beat",
                       "kill_on": "downbeat",
                       "transition_in": "fade",
                       "transition_seconds": 0.0,
                       "source": "replay"} for _ in range(n)],
        "output_plan": {"fade_in_seconds": 0.5,
                        "fade_out_seconds": 1.0, "bgm_volume": 0.55,
                        "game_volume": 0.9, "beat_pulse": 0.4,
                        "sfx_ducking": "medium", "reason": "x"},
        "reason": "x"}


ANALYSIS = {"duration": 90.0, "bpm": 200.0,
            "energy_curve": [0.5] * 180,
            "beats": [round(i * 0.3, 3) for i in range(300)],
            "downbeats": [round(i * 1.2, 3) for i in range(75)]}
KILLS = [{"time": 100.0 + 90 * i, "skillshot": i % 3 == 0,
          "multi_kill_count": 1, "killer": "Yasuo",
          "victim": "V"} for i in range(13)]
CFG = {"ai_required": True, "ai_director": True,
       "target_duration_seconds": (25.0, 50.0)}


class TemporalCaps(unittest.TestCase):
    def test_tmix_capped_at_2(self):
        for mb in ("low", "medium", "strong"):
            self.assertIn("tmix=frames=2", oc._tmix_filter(mb))
        self.assertIsNone(oc._tmix_filter("none"))

    def test_shake_freq_capped(self):
        self.assertLessEqual(oc._shake_freq_rad(
            {"shake_frequency": 100.0}), 40.0)
        self.assertLessEqual(oc._shake_freq_rad({}) / 6.2832, 6.4)

    def test_pulse_width_under_50ms_at_bpm200(self):
        self.assertLessEqual(oc._pulse_width_ms(0.3), 50)


class AllKillsContract(unittest.TestCase):
    def test_target_range_fits_13_kills(self):
        lo, hi = ad._master_target_range(CFG, 90.0, 13)
        self.assertGreaterEqual(hi, 58.5)
        self.assertLessEqual(lo, hi)

    def test_segment_fill(self):
        self.assertAlmostEqual(ad.segment_fill(_global()), 1.0,
                               places=2)
        bad = _global(dur=28.6)
        bad["edit_plan"] = bad["edit_plan"][:5]
        self.assertLess(ad.segment_fill(bad), 0.90)

    def test_global_prompt_demands_all_kills(self):
        prompt = ad.build_global_prompt(ANALYSIS, KILLS, CFG)
        self.assertIn("全て", prompt)
        self.assertIn("13件", prompt)

    def test_validate_never_drops_kills(self):
        result = _global(dur=30.0)  # segment too short for edit sum
        result["shots"] = [_shot() for _ in range(13)]
        plan = ad.validate_master_plan(result, ANALYSIS, KILLS, CFG)
        self.assertEqual(sorted(plan["kill_order"]), list(range(13)))

    def test_split_inference_all_13(self):
        presets = ["orbit_right", "push_in", "high_crane",
                   "orbit_left"]
        effects = ["flash", "ca_pulse", "bloom_burst",
                   "zoom_punch", "none"]
        colors = ["gold", "cyan", "red", "violet", "orange"]
        side = [_global()]
        for i in range(13):
            side.append({"shots": [_shot(
                camera_preset=presets[i % 4],
                kill_effect=effects[i % 5],
                skillshot_color=colors[i % 5])]})
        with mock.patch.object(ad, "_cache_get", return_value=None), \
                mock.patch.object(ad, "_cache_set"), \
                mock.patch.object(ad, "_unload_ollama"), \
                mock.patch.object(ad, "_ask_ollama",
                                  side_effect=side) as ask:
            plan = ad.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=lambda m: None)
        self.assertIsNotNone(plan)
        self.assertEqual(sorted(plan["kill_order"]), list(range(13)))
        self.assertEqual(len(plan["shots"]), 13)
        self.assertEqual(ask.call_count, 14)  # 1 global + 13 shots

    def test_split_rejects_missing_kill_after_retries(self):
        bad = _global()
        bad["kill_order"] = [0, 1, 2, 3, 4]
        with mock.patch.object(ad, "_cache_get", return_value=None), \
                mock.patch.object(ad, "_unload_ollama"), \
                mock.patch.object(ad, "_ask_ollama",
                                  return_value=bad):
            plan = ad.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=lambda m: None)
        self.assertIsNone(plan)


class BeatGridPlacement(unittest.TestCase):
    def test_plan_shots_13_kills_on_downbeats(self):
        events = [{"type": "kill", "time": k["time"],
                   "skillshot": False, "multi_kill_count": 1}
                  for k in KILLS]
        music = {"duration": 58.5, "start": 10.0, "end": 68.5,
                 "bpm": 200.0,
                 "beats_in": [round(b - 10.0, 3) for b in ANALYSIS["beats"] if 10.0 <= b <= 68.5],
                 "downbeats_in": [round(b - 10.0, 3) for b in ANALYSIS["downbeats"] if 10.0 <= b <= 68.5],
                 "climax_t": 50.0, "energy_curve": [0.5] * 117}
        edit = _global()["edit_plan"]
        plan = oc.plan_shots(events, music, dict(CFG),
                             selected_kills=list(KILLS),
                             edit_plan=edit)
        shots = plan["shots"]
        self.assertEqual(len(shots), 13)
        bs = oc.measure_beat_sync(shots, music["beats_in"],
                                  music["downbeats_in"])
        self.assertLessEqual(max(bs["kill_downbeat_delta_ms"]), 100)
        self.assertLessEqual(max(bs["cut_beat_delta_ms"][1:]), 60)


if __name__ == "__main__":
    unittest.main()
