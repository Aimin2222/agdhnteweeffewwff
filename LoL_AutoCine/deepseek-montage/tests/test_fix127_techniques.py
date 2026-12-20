"""fix127: 21 character-ROI / skill-emphasis techniques
(Aimin 2026-12-20: 全部いれよ).

Every id must be in the catalog (full + compact), carry a
system tag, and actually execute: video ids in both render
paths (_render_shot_base via _technique_extra_filters and
_build_shot_filters), zoom ids in _build_zoom_expr, speed
ids in the ramp segments, aud ids in the BGM mix.
fx_mosaic_character is character-ROI only with NO count
cap (Aimin: 回数はAIが判断すればいい).
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc

EXPECTED = (
    "fx_mosaic_character", "fx_pixel_dissolve",
    "fx_skill_aura", "fx_skill_outline",
    "fx_skill_color_wash", "fx_background_desat",
    "fx_depth_blur", "fx_skill_impact_ring",
    "fx_speed_lines", "fx_chromatic_burst",
    "fx_impact_frame", "fx_skill_slow", "fx_skill_push",
    "fx_pre_skill_darken", "fx_skill_anticipation_zoom",
    "fx_target_lock_reticle", "fx_time_dilation",
    "fx_skill_release", "fx_ground_ripple",
    "aud_skill_duck", "aud_skill_accent",
)


def _shot(**over):
    shot = {"shot_id": "shot-001", "skillshot": True,
            "ai_skillshot_emphasis": 0.9,
            "ai_skillshot_timing": "pre_kill",
            "ai_skillshot_color": "violet",
            "ai_saturation": 1.1, "ai_contrast": 1.05,
            "ai_flash_brightness": 0.1, "ai_shake": 0.5,
            "ai_bloom_opacity": 0.1, "ai_kill_effect": "flash",
            "ai_punch": 0.15, "ai_cinema_bar_fraction": 0.06,
            "output_start": 10.0, "output_end": 14.0,
            "pre_kill_seconds": 3.0}
    shot.update(over)
    return shot


def _cfg(**over):
    cfg = dict(oc.DEFAULT_CONFIG)
    cfg.update(resolution=(640, 360))
    cfg.update(over)
    return cfg


class CatalogTest(unittest.TestCase):
    def test_all_21_registered(self):
        self.assertEqual(len(EXPECTED), 21)
        self.assertEqual(set(ad.FIX127_TECHNIQUES),
                         set(EXPECTED))
        for tid in EXPECTED:
            self.assertIn(tid, ad.VALID_TECHNIQUES)
            self.assertIn(tid, ad.TECHNIQUE_SYSTEMS)
            self.assertIn(tid, ad.TECHNIQUE_CATALOG)
            self.assertIn(tid, ad.TECHNIQUE_CATALOG_COMPACT)

    def test_new_systems(self):
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["fx_mosaic_character"],
            "masking")
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["fx_skill_aura"],
            "character_follow")
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["fx_speed_lines"],
            "skill_emphasis")
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["aud_skill_duck"], "audio")
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["fx_skill_slow"], "temporal")
        self.assertEqual(
            ad.TECHNIQUE_SYSTEMS["fx_skill_push"], "camera")

    def test_mosaic_roi_only_no_cap_in_catalog(self):
        self.assertIn("キャラ周囲だけ", ad.TECHNIQUE_CATALOG)
        self.assertIn("回数上限なし", ad.TECHNIQUE_CATALOG)
        self.assertIn("回数上限なし",
                      ad.TECHNIQUE_CATALOG_COMPACT)
        # many mosaic shots: no gate problem about the count
        rows = [{"techniques": ["fx_mosaic_character",
                                "cam_orbit_sweep"],
                 "kill_effect": "flash",
                 "skillshot_color": "cyan",
                 "speed_ramp_fast": 1.2,
                 "speed_ramp_slow": 0.6}
                for _ in range(3)]
        problems = ad.system_diversity_problems(rows)
        self.assertFalse(
            any("mosaic" in p for p in problems), problems)
        m = ad.diversity_metrics(rows)
        self.assertEqual(m["mosaic_character_count"], 3)
        self.assertEqual(m["fix127_technique_count"], 3)

    def test_conflict_gate(self):
        rows = [{"techniques": ["aud_skill_duck",
                                "aud_skill_accent"]}]
        problems = ad.system_diversity_problems(rows)
        self.assertTrue(any("technique_conflict" in p
                            for p in problems), problems)

    def test_impact_frame_high_risk(self):
        self.assertIn("fx_impact_frame",
                      ad.HIGH_RISK_TECHNIQUES)


class VideoFilterTest(unittest.TestCase):
    def test_each_video_technique_builds_a_graph(self):
        for tid in oc._FIX127_VIDEO_TECHNIQUES:
            fs = oc._technique127_filters(
                _shot(ai_techniques=[tid]), 3.0, cfg={},
                w=640, h=360)
            self.assertEqual(len(fs), 1, tid)
            self.assertTrue(fs[0], tid)

    def test_mosaic_is_roi_crop_not_full_frame(self):
        fs = oc._technique127_filters(
            _shot(ai_techniques=["fx_mosaic_character"]),
            3.0, cfg={}, w=1920, h=1080)
        # ROI crop smaller than the frame, pixelize inside it
        self.assertIn("crop=460:474:", fs[0])
        self.assertIn("pixelize=", fs[0])
        self.assertNotIn("crop=1920:1080", fs[0])

    def test_both_render_paths_execute(self):
        tech = ["fx_mosaic_character", "fx_skill_aura",
                "fx_background_desat", "fx_speed_lines"]
        joined = ",".join(oc._build_shot_filters(
            _shot(ai_techniques=tech), _cfg(), 3.0, 30))
        self.assertIn("pixelize=", joined)
        self.assertIn("hue=s=0.12", joined)
        extras = ",".join(oc._technique_extra_filters(
            _shot(ai_techniques=tech), 3.0, cfg={},
            w=640, h=360))
        self.assertIn("pixelize=", extras)
        self.assertIn("hue=s=0.12", extras)
        src = pathlib.Path(oc.__file__).read_text(
            encoding="utf-8")
        # main path and 3D path both call the shared helper
        self.assertGreaterEqual(
            src.count("_technique_extra_filters(\n"), 2)

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_all_video_graphs_run_chained(self):
        fs = oc._technique127_filters(
            _shot(ai_techniques=list(
                oc._FIX127_VIDEO_TECHNIQUES)),
            3.0, cfg={}, w=640, h=360)
        self.assertEqual(len(fs), 15)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-f", "lavfi", "-i",
             "testsrc2=s=640x360:r=30:d=4",
             "-vf", ",".join(fs), "-f", "null", "-"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         proc.stderr[-400:])

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_build_shot_filters_graph_runs(self):
        vf = ",".join(oc._build_shot_filters(
            _shot(ai_techniques=["fx_mosaic_character",
                                 "fx_skill_outline",
                                 "fx_depth_blur",
                                 "fx_impact_frame"]),
            _cfg(), 3.0, 30))
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-f", "lavfi", "-i",
             "testsrc2=s=640x360:r=30:d=4",
             "-vf", vf, "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         proc.stderr[-400:])

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_render_shot_base_graph_runs(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src_v = td / "src.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats",
                 "-f", "lavfi", "-i",
                 "testsrc2=s=640x360:r=30:d=5",
                 "-f", "lavfi", "-i",
                 "anullsrc=channel_layout=stereo:"
                 "sample_rate=48000",
                 "-t", "5", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-c:a", "aac",
                 str(src_v)],
                check=True, capture_output=True, timeout=120)
            shot = _shot(
                start=0.0, end=4.0, anchor_time=3.0,
                source_kind="recording",
                ai_techniques=["fx_mosaic_character",
                               "fx_skill_color_wash",
                               "fx_target_lock_reticle",
                               "fx_ground_ripple"])
            out = td / "shot.mp4"
            with mock.patch.object(
                    oc, "_bench_block_choice",
                    return_value={"encode": "cpu",
                                  "scale": "cpu"}), \
                    mock.patch.object(
                        oc, "_gpu_state",
                        return_value={"nvenc": False,
                                      "reason": "test"}):
                oc._render_shot_base(
                    shot, str(src_v), _cfg(ai_required=False),
                    out, 30, 5.0, True)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)


class ZoomSpeedAudioTest(unittest.TestCase):
    def test_zoom_techniques_in_expr(self):
        base = oc._build_zoom_expr(_shot(), 3.0, 5.0, 60,
                                   _cfg())
        push = oc._build_zoom_expr(
            _shot(ai_techniques=["fx_skill_push"]),
            3.0, 5.0, 60, _cfg())
        self.assertNotEqual(base, push)
        self.assertIn("0.08*exp(", push)
        anti = oc._build_zoom_expr(
            _shot(ai_techniques=[
                "fx_skill_anticipation_zoom"]),
            3.0, 5.0, 60, _cfg())
        self.assertIn("0.035*clip(", anti)

    def test_speed_techniques_split_segments(self):
        shot = {"pre_kill_seconds": 3.0,
                "speed_ramp": {"segments": [
                    {"start": 0.0, "end": 2.55,
                     "speed": 1.06},
                    {"start": 2.55, "end": 3.45,
                     "speed": 0.6},
                    {"start": 3.45, "end": 5.0,
                     "speed": 1.0}]}}
        changed = ad._apply_skill_speed_techniques(
            shot, ["fx_skill_slow", "fx_time_dilation"])
        self.assertTrue(changed)
        segs = shot["speed_ramp"]["segments"]
        # contiguous coverage preserved
        self.assertEqual(segs[0]["start"], 0.0)
        self.assertEqual(segs[-1]["end"], 5.0)
        for a, b in zip(segs, segs[1:]):
            self.assertAlmostEqual(a["end"], b["start"])
        slow = [s for s in segs if s["speed"] == 0.50]
        self.assertEqual(len(slow), 2)
        # skill slow window around cast (3.0-1.5=1.5)
        self.assertAlmostEqual(slow[0]["start"], 1.2)
        # dilation window around the kill
        self.assertAlmostEqual(slow[1]["start"], 2.8)

    def test_audio_events_and_volume(self):
        shots = [_shot(ai_techniques=["aud_skill_duck"]),
                 _shot(output_start=20.0,
                       ai_techniques=["aud_skill_accent"]),
                 _shot(output_start=30.0,
                       ai_techniques=["fx_skill_aura"])]
        events = oc._skill_audio_events(shots)
        self.assertEqual(events, [(11.5, "aud_skill_duck"),
                                  (21.5, "aud_skill_accent")])
        filt = oc._skill_audio_volume_filter(
            {"ai_skill_audio_events": events}, 0.8)
        self.assertIn("-0.45*exp(", filt)
        self.assertIn("+0.35*exp(", filt)
        self.assertEqual(
            oc._skill_audio_volume_filter({}, 0.8),
            "volume=0.8")

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_audio_filter_runs(self):
        filt = oc._skill_audio_volume_filter(
            {"ai_skill_audio_events":
             [(1.5, "aud_skill_duck"),
              (3.0, "aud_skill_accent")]}, 0.8)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-f", "lavfi", "-i",
             "sine=frequency=440:duration=4",
             "-af", filt, "-f", "null", "-"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         proc.stderr[-400:])


if __name__ == "__main__":
    unittest.main()
