"""fix130 render side: 2 kill effects, radial ROI blur,
blur/opacity budgets, shake kinds x intensity, new fx,
kill-moment camera techniques, unknown-id logging.
Both render paths: _build_shot_filters (3D) and the shared
_technique_extra_filters / _kill_effect_filters used by
_render_shot_base (main)."""
import io
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc


def _shot(**over):
    shot = {"shot_id": "shot-130", "skillshot": True,
            "ai_skillshot_emphasis": 0.9,
            "ai_skillshot_timing": "pre_kill",
            "ai_skillshot_color": "cyan",
            "ai_saturation": 1.1, "ai_contrast": 1.05,
            "ai_flash_brightness": 0.1, "ai_shake": 0.5,
            "ai_bloom_opacity": 0.1,
            "ai_kill_effect": "flash",
            "ai_punch": 0.15, "ai_cinema_bar_fraction": 0.06,
            "ai_motion_blur": "none",
            "output_start": 10.0, "output_end": 14.0,
            "pre_kill_seconds": 3.0}
    shot.update(over)
    return shot


def _cfg(**over):
    cfg = dict(oc.DEFAULT_CONFIG)
    cfg.update(resolution=(640, 360))
    cfg.update(over)
    return cfg


class EffectiveKillEffectsTest(unittest.TestCase):
    def test_max2_in_technique_order(self):
        shot = _shot(ai_kill_effect="zoom_punch",
                     ai_techniques=["fx_edge_pop",
                                    "fx_radial_blur",
                                    "fx_lens_barrel"])
        effs = oc._effective_kill_effects(shot)
        self.assertEqual([e for e, _ in effs],
                         ["edge_pop", "radial_blur"])
        self.assertEqual([s for _, s in effs],
                         ["fx_edge_pop", "fx_radial_blur"])

    def test_declared_fallback_and_dedupe(self):
        self.assertEqual(
            oc._effective_kill_effects(
                _shot(ai_techniques=["cam_orbit_sweep"])),
            [("flash", None)])
        shot = _shot(ai_techniques=["fx_edge_pop",
                                    "fx_edge_pop",
                                    "fx_rotate_tilt"])
        self.assertEqual(
            [e for e, _ in oc._effective_kill_effects(shot)],
            ["edge_pop", "rotate_tilt"])

    def test_both_effects_execute_3d_path(self):
        shot = _shot(ai_techniques=["fx_radial_blur",
                                    "fx_edge_pop"])
        joined = ",".join(oc._build_shot_filters(
            shot, _cfg(), 3.0, 30))
        self.assertIn("gblur=sigma=2.0", joined)   # radial
        self.assertIn("unsharp=", joined)          # edge_pop

    def test_second_effect_ca_and_mono(self):
        shot = _shot(ai_techniques=[
            "fx_edge_pop", "fx_chromatic_aberration"])
        joined = ",".join(oc._build_shot_filters(
            shot, _cfg(), 3.0, 30))
        self.assertIn("unsharp=", joined)
        self.assertIn("rgbashift=", joined)


class RadialBlurTest(unittest.TestCase):
    def test_sigma_roi_fade_window(self):
        frag = oc._radial_blur_graph(_shot(), 3.0, 640, 360)
        self.assertIn("gblur=sigma=2.0", frag)
        self.assertIn("crop=", frag)          # sharp ROI
        self.assertIn("overlay=", frag)
        self.assertIn("fade=t=in:st=2.850:d=0.100", frag)
        self.assertIn("fade=t=out:st=3.050:d=0.100", frag)
        self.assertNotIn("enable=", frag)     # no hard gate

    def test_roi_follows_target_coords(self):
        left = oc._target_roi(
            _shot(target_focus={"x": 0.25, "y": 0.5}),
            640, 360)
        centre = oc._target_roi(_shot(), 640, 360)
        self.assertLess(left[0], centre[0])


class BudgetTest(unittest.TestCase):
    def test_blur_budget_drops_weakest_keeps_kill(self):
        shot = _shot(
            ai_motion_blur="strong",
            ai_techniques=["fx_radial_blur",
                           "fx_directional_blur",
                           "fx_soft_focus",
                           "fx_zoom_blur_center"])
        effs = oc._effective_kill_effects(shot)
        dropped = oc._blur_budget_dropped(shot, effs)
        layers = oc._blur_layers(shot, effs)
        self.assertLessEqual(len(layers) - len(dropped), 2)
        self.assertIn("tech:fx_soft_focus", dropped)
        self.assertNotIn("kill:radial_blur", dropped)
        # dropped technique produces no fragment
        extras = ",".join(oc._technique_extra_filters(
            shot, 3.0, cfg={}, w=640, h=360,
            dropped=dropped))
        self.assertNotIn("gblur=sigma=1.2", extras)

    def test_opacity_budget_cap_proportional(self):
        shot = _shot(ai_bloom_opacity=0.30,
                     ai_techniques=["fx_skill_aura"])
        budget = oc._glow_opacity_budget(shot, 3.0, cfg={})
        total = (budget["bloom"] + budget["glow"]
                 + budget["aura"])
        self.assertLessEqual(total, 0.1801)
        self.assertGreater(budget["total_before"], 0.18)
        # proportional: ratios preserved
        self.assertAlmostEqual(
            budget["bloom"] / budget["aura"], 0.30 / 0.38,
            places=2)

    def test_aura_fragment_uses_budget(self):
        shot = _shot(ai_techniques=["fx_skill_aura"],
                     ai_bloom_opacity=0.0, skillshot=False,
                     ai_skillshot_emphasis=0.0)
        frag = oc._technique127_filters(
            shot, 3.0, cfg={}, w=640, h=360)[0]
        self.assertIn("colorchannelmixer=aa=0.180", frag)


class ShakeTest(unittest.TestCase):
    def test_each_kind_differs_and_intensity_scales(self):
        frags = {}
        for tid in oc._FIX130_SHAKE_TECHNIQUES:
            weak = oc._shake130_filters(
                _shot(ai_techniques=[tid],
                      shake_intensity="weak"),
                3.0, 640, 360)
            strong = oc._shake130_filters(
                _shot(ai_techniques=[tid],
                      shake_intensity="strong"),
                3.0, 640, 360)
            self.assertEqual(len(weak), 1, tid)
            self.assertNotEqual(weak[0], strong[0], tid)
            frags[tid] = weak[0]
        self.assertEqual(len(set(frags.values())), 5)
        # spec frequencies present
        self.assertIn("2*PI*7.0", frags["shake_translate_x"])
        self.assertIn("2*PI*9.0", frags["shake_translate_y"])
        self.assertIn("2*PI*11.0", frags["shake_rotate_snap"])
        self.assertIn("2*PI*4.0", frags["shake_sway"])
        self.assertIn("2*PI*2.5", frags["shake_bass_pulse"])

    def test_amplitude_sum_cap(self):
        shot = _shot(
            ai_techniques=list(oc._FIX130_SHAKE_TECHNIQUES),
            shake_intensity="strong")
        frags = oc._shake130_filters(shot, 3.0, 640, 360)
        # 5 strong = 5.0 units -> scale 0.3, translate amp
        # 12*0.3=3.60 in the fragment
        self.assertIn("3.60*exp(", frags[0])

    def test_old_shake_coexists(self):
        extras = ",".join(oc._technique_extra_filters(
            _shot(ai_techniques=["fx_directional_shake",
                                 "shake_sway"]),
            3.0, cfg={}, w=640, h=360))
        self.assertIn("rotate=angle=0.02*sin(t*70)", extras)
        self.assertIn("2*PI*4.0", extras)


class NewFxTest(unittest.TestCase):
    MARKERS = {
        "fx_rgb_split": "rgbashift=rh=10",
        "fx_anamorphic_streak": "gblur=sigma=18:sigmaV=1",
        "fx_halation": "colorbalance=rs=0.18",
        "col_duotone": "hue=s=0.05",
        "col_split_tone": "colorbalance=rs=-0.06:bs=0.10",
        "fx_zoom_blur_center": "gblur=sigma=3.0",
        "fx_silhouette_glow": "edgedetect=",
        "fx_afterimage": "tmix=frames=3",
        "fx_shockwave": "drawbox=",
        "fx_particle_burst": "noise=alls=16",
    }

    def test_each_fx_both_paths(self):
        for tid, marker in self.MARKERS.items():
            shot = _shot(ai_techniques=[tid])
            joined3d = ",".join(oc._build_shot_filters(
                shot, _cfg(), 3.0, 30))
            self.assertIn(marker, joined3d, tid)
            # main path = kill-effect builder + extra filters
            effs = oc._effective_kill_effects(shot)
            main = ",".join(
                oc._kill_effect_filters(
                    effs, shot, 3.0, 640, 360, cfg={})
                + oc._technique_extra_filters(
                    shot, 3.0, cfg={}, w=640, h=360))
            self.assertIn(marker, main, tid)
            self.assertIn("fade=t=in", main, tid)

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_all_new_fx_and_shake_and_cam_run(self):
        tech = (list(oc._FIX130_FX_TECHNIQUES)
                + list(oc._FIX130_SHAKE_TECHNIQUES)
                + [t for t in oc._FIX130_CAM_TECHNIQUES
                   if t not in ("cam_hold_still",
                                "cam_hold_angle")])
        shot = _shot(ai_techniques=tech,
                     shake_intensity="strong")
        frags = oc._technique_extra_filters(
            shot, 2.0, cfg={}, w=640, h=360)
        # fx_afterimage runs as kill effect, not extra
        frags += oc._kill_effect_filters(
            oc._effective_kill_effects(shot), shot, 2.0,
            640, 360, cfg={})
        frags.append(oc._radial_blur_graph(shot, 2.0,
                                           640, 360))
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-f", "lavfi", "-i",
             "testsrc2=s=640x360:r=30:d=4",
             "-vf", ",".join(frags), "-f", "null", "-"],
            capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         proc.stderr[-600:])


class CameraTechniqueTest(unittest.TestCase):
    def test_18_ids_each_produces_fragment(self):
        self.assertEqual(len(oc._FIX130_CAM_TECHNIQUES), 18)
        frags = {}
        for tid in oc._FIX130_CAM_TECHNIQUES:
            got = oc._cam130_filters(
                _shot(ai_techniques=[tid]), 3.0, 640, 360)
            if tid in ("cam_hold_still", "cam_hold_angle"):
                self.assertEqual(got, [], tid)
                continue
            self.assertTrue(got, tid)
            frags[tid] = got[0]
        self.assertGreaterEqual(len(set(frags.values())), 12)

    def test_camera_kill_moment_contract(self):
        shot = _shot(ai_camera_kill_moment={
            "primary_technique": "cam_push_in_fast",
            "secondary_technique": "cam_orbit_reverse",
            "intensity": "strong", "timing": "before"})
        entries = oc._camera_kill_moment_entries(shot)
        self.assertEqual([e[0] for e in entries],
                         ["cam_push_in_fast",
                          "cam_orbit_reverse"])
        frags = oc._cam130_filters(shot, 3.0, 640, 360)
        # push_in (editing) executes; orbit_reverse is
        # filming-route via the moment, not double-executed
        self.assertEqual(len(frags), 1)
        # timing before: sigmoid centre at kill-0.35
        self.assertIn("t-2.650", frags[0])
        filmed = _shot(
            ai_camera_kill_moment={
                "primary_technique": "cam_orbit_reverse",
                "intensity": "medium", "timing": "at"})
        self.assertEqual(
            oc._cam130_filters(filmed, 3.0, 640, 360), [])
        # same id via ai_techniques post-approximates
        legacy = _shot(ai_techniques=["cam_orbit_reverse"])
        self.assertTrue(
            oc._cam130_filters(legacy, 3.0, 640, 360))

    def test_cam_both_paths_and_hold_suppresses_shake(self):
        shot = _shot(ai_camera_kill_moment={
            "primary_technique": "cam_push_in_fast",
            "secondary_technique": "cam_fov_wide",
            "intensity": "medium", "timing": "at"})
        joined = ",".join(oc._build_shot_filters(
            shot, _cfg(), 3.0, 30))
        self.assertIn("lenscorrection=", joined)
        extras = ",".join(oc._technique_extra_filters(
            shot, 3.0, cfg={}, w=640, h=360))
        self.assertIn("lenscorrection=", extras)
        hold = _shot(shot_id="shot-hold",
                     ai_camera_kill_moment={
                         "primary_technique": "cam_hold_still",
                         "intensity": "medium",
                         "timing": "at"},
                     ai_techniques=["shake_translate_x"])
        extras = ",".join(oc._technique_extra_filters(
            hold, 3.0, cfg={}, w=640, h=360))
        self.assertNotIn("2*PI*7.0", extras)


class UnknownTechniqueTest(unittest.TestCase):
    def test_unknown_logged_known_label_not(self):
        shot = _shot(shot_id="shot-unknown130",
                     ai_techniques=["cam_push_in_fast",
                                    "fx_no_such_thing"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            oc._technique_extra_filters(
                shot, 3.0, cfg={}, w=640, h=360)
        out = buf.getvalue()
        self.assertIn("[TECHNIQUE]", out)
        self.assertIn("fx_no_such_thing", out)
        self.assertNotIn("cam_push_in_fast", out.split(
            "unknown=")[-1])


class MainPathRenderTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_render_shot_base_two_effects_new_fx_cam(self):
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
                ai_kill_effect="zoom_punch",
                ai_techniques=["fx_radial_blur",
                               "fx_edge_pop", "fx_rgb_split",
                               "shake_translate_x",
                               "cam_push_in_snap"],
                shake_intensity="medium")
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
                    shot, str(src_v),
                    _cfg(ai_required=False), out, 30, 5.0,
                    True)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
