"""fix125 (one_click): skillshot glow/color_wash execution in
both render paths, capture_passes budget/dedupe/critic cfg,
GPU/CPU bench actually driving shot scale + repair encode,
AI inference timings visibility.

Audit findings fixed here:
- ai_skillshot_color never reached a filter; _build_shot_
  filters ignored emphasis/timing/color and used between()
  brightness/saturation steps; fx_/col_ technique extras only
  executed under rotate_tilt.
- capture pattern[0] was never filmed (base clip + label
  overwrite), duplicate patterns were filmed twice, critic
  got cfg={} (vlm settings ignored), no budget/timing log.
- scale bench fed CPU lavfi frames to scale_cuda (always
  failed -> cpu won by default); shot-base scale and repair
  encode ignored the bench winner; [ENCODER] log lied.
- critic inference lumped inside render; per-version timings
  overwritten; no ai_total.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc


def _src():
    return pathlib.Path(oc.__file__).read_text(encoding="utf-8")


def _skill_shot(**over):
    shot = {"shot_id": "shot-001", "skillshot": True,
            "ai_skillshot_emphasis": 0.9,
            "ai_skillshot_timing": "pre_kill",
            "ai_skillshot_color": "violet",
            "ai_saturation": 1.1, "ai_contrast": 1.05,
            "ai_flash_brightness": 0.1, "ai_shake": 0.5,
            "ai_bloom_opacity": 0.1, "ai_kill_effect": "flash",
            "output_start": 10.0, "output_end": 14.0}
    shot.update(over)
    return shot


class SkillshotPulseTest(unittest.TestCase):
    def test_legacy_offsets_kept_without_cfg(self):
        c, amp, ca = oc._skillshot_pulse(_skill_shot(), 3.0)
        self.assertAlmostEqual(c, 2.65)  # fix114 behaviour
        self.assertAlmostEqual(amp, 0.27)
        self.assertEqual(ca, 5)

    def test_pre_kill_is_skill_cast_1p5s(self):
        c, _, _ = oc._skillshot_pulse(
            _skill_shot(), 3.0, cfg={})
        self.assertAlmostEqual(c, 1.5)

    def test_beat_snap(self):
        # output 10.0 + local 1.5 = 11.5; grid 0.1 + n*0.3
        # nearest beat 11.5 exactly; shift output_start to
        # force a snap move.
        shot = _skill_shot(output_start=10.1)
        c, _, _ = oc._skillshot_pulse(
            shot, 3.0,
            cfg={"_beat_period": 0.3, "_beat_first": 0.1})
        # centre output time must be on the beat grid
        out_t = 10.1 + c
        self.assertAlmostEqual(
            (out_t - 0.1) / 0.3, round((out_t - 0.1) / 0.3),
            places=6)

    def test_skill_cast_time_beats_approx(self):
        shot = _skill_shot(anchor_time=103.0,
                           skill_cast_time=101.8)
        c, _, _ = oc._skillshot_pulse(shot, 3.0, cfg={})
        self.assertAlmostEqual(c, 1.8)

    def test_ai_beat_index_wins(self):
        shot = _skill_shot(ai_skillshot_beat_index=40)
        c, _, _ = oc._skillshot_pulse(
            shot, 3.0,
            cfg={"_beat_period": 0.3, "_beat_first": 0.1})
        self.assertAlmostEqual(c, 0.1 + 40 * 0.3 - 10.0)


class SkillshotFxTest(unittest.TestCase):
    def test_fx_plan_and_wash_colors(self):
        fx = oc._skillshot_fx(_skill_shot(), 3.0, cfg={})
        self.assertEqual(fx["color"], "violet")
        self.assertAlmostEqual(fx["center"], 1.5)
        wash = oc._skillshot_wash_filter(fx)
        self.assertIn("colorbalance=", wash)
        self.assertIn("bs=0.126", wash)  # violet blue wash
        for color in ("gold", "cyan", "orange", "red"):
            fx2 = oc._skillshot_fx(
                _skill_shot(ai_skillshot_color=color), 3.0,
                cfg={})
            self.assertIn("colorbalance=",
                          oc._skillshot_wash_filter(fx2))

    def test_no_fx_when_emphasis_zero(self):
        self.assertIsNone(oc._skillshot_fx(
            _skill_shot(ai_skillshot_emphasis=0.0), 3.0,
            cfg={}))

    def test_named_technique_forces_fx(self):
        fx = oc._skillshot_fx(
            {"ai_techniques": ["fx_skill_glow"],
             "ai_skillshot_emphasis": 0.0,
             "ai_skillshot_timing": "kill"}, 2.0, cfg={})
        self.assertIsNotNone(fx)
        self.assertGreater(fx["glow_opacity"], 0)

    def test_glow_graph_timed_alpha_fades(self):
        fx = oc._skillshot_fx(_skill_shot(), 3.0, cfg={})
        graph = oc._skillshot_glow_graph(fx, 320, 180, 18)
        self.assertIn("[sblur]", graph)
        self.assertIn("fade=t=in:st=1.320:d=0.18:alpha=1",
                      graph)
        self.assertIn("colorchannelmixer=aa=0.270", graph)


class BothRenderPathsTest(unittest.TestCase):
    def _cfg(self, **over):
        cfg = dict(oc.DEFAULT_CONFIG)
        cfg.update(resolution=(320, 180))
        cfg.update(over)
        return cfg

    def test_build_shot_filters_executes_fx(self):
        joined = ",".join(oc._build_shot_filters(
            _skill_shot(), self._cfg(), 3.0, 60))
        self.assertIn("colorbalance=", joined)   # color_wash
        self.assertIn("[sblur]", joined)         # fx_skill_glow
        self.assertIn("exp(-pow(", joined)       # smooth pulse
        self.assertNotIn("between(t,", joined)   # no step flash

    def test_technique_extras_not_rotate_only(self):
        shot = _skill_shot(
            ai_techniques=["col_teal_orange"],
            ai_kill_effect="flash")
        joined = ",".join(oc._build_shot_filters(
            shot, self._cfg(), 3.0, 60))
        self.assertIn("rs=0.08", joined)  # col_teal_orange

    def test_main_path_wired(self):
        src = _src()
        self.assertIn("_skillshot_fx(shot, kill_rel, cfg=cfg)",
                      src)
        self.assertIn("_skillshot_wash_filter(_ss_fx)", src)
        self.assertIn("_skillshot_glow_graph(", src)

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_build_shot_filters_graph_runs(self):
        vf = ",".join(oc._build_shot_filters(
            _skill_shot(), self._cfg(), 3.0, 30))
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-nostats",
             "-f", "lavfi", "-i",
             "testsrc2=s=320x180:r=30:d=4",
             "-vf", vf, "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])

    @unittest.skipUnless(shutil.which("ffmpeg"),
                         "ffmpeg required")
    def test_render_shot_base_graph_runs(self):
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            src_v = td / "src.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats",
                 "-f", "lavfi", "-i",
                 "testsrc2=s=320x180:r=30:d=5",
                 "-f", "lavfi", "-i",
                 "anullsrc=channel_layout=stereo:"
                 "sample_rate=48000",
                 "-t", "5", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-c:a", "aac",
                 str(src_v)],
                check=True, capture_output=True, timeout=120)
            shot = _skill_shot(
                start=0.0, end=4.0, anchor_time=3.0,
                source_kind="recording",
                ai_cinema_bar_fraction=0.06)
            cfg = self._cfg(ai_required=False)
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
                    shot, str(src_v), cfg, out, 30, 5.0, True)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)


class CapturePassTest(unittest.TestCase):
    def test_patterns_deduped(self):
        shot = {"ai_capture_passes": [
            {"preset": "push_in", "distance_band": "close",
             "pitch_band": "low"},
            {"preset": "push_in", "distance_band": "close",
             "pitch_band": "low"},
            {"preset": "high_crane", "distance_band": "far",
             "pitch_band": "high"},
            "bogus"]}
        pats = oc._capture_pass_patterns(shot)
        self.assertEqual(len(pats), 2)
        self.assertEqual(pats[1]["preset"], "high_crane")

    def test_budget_default_is_ai_allocation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MONTAGE_CAPTURE_PASS_MAX_EXTRA",
                           None)
            self.assertIsNone(
                oc._capture_pass_extra_budget({}))
            self.assertEqual(
                oc._capture_pass_extra_budget(
                    {"capture_pass_max_extra": 3}), 3)

    def test_film_passes_critic_cfg_and_timings(self):
        from montage_studio import replay_film as rf
        from montage_studio import video_critic as vc
        filmed = []

        def fake_film(shot, out_path, progress):
            out_path = pathlib.Path(out_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"x")
            filmed.append((shot.get("ai_camera_preset"),
                           str(out_path)))
            return str(out_path)

        seen_cfg = {}

        def fake_select(shot, clips, cfg, progress):
            seen_cfg.update(cfg)
            return 1

        shot = {"shot_id": "shot-001", "start": 100.0,
                "end": 105.0, "anchor_time": 103.0,
                "camera": {},
                "ai_capture_passes": [
                    {"preset": "push_in",
                     "distance_band": "close",
                     "pitch_band": "low"},
                    {"preset": "push_in",
                     "distance_band": "close",
                     "pitch_band": "low"},
                    {"preset": "high_crane",
                     "distance_band": "far",
                     "pitch_band": "high"}]}
        vplan = {"shots": [shot]}
        with tempfile.TemporaryDirectory() as td:
            target = str(pathlib.Path(td) / "out.mp4")
            oc._FILM_CACHE.clear()
            with mock.patch.object(rf, "film_shot", fake_film), \
                    mock.patch.object(
                        vc, "select_capture_pass", fake_select), \
                    mock.patch.object(
                        oc, "solve_camera_for_shots",
                        lambda plan, cfg: plan):
                n = oc._film_3d_shots(
                    vplan, "replayonly", target, lambda m: None,
                    cfg={"vlm_model": "test-vlm"})
            self.assertEqual(n, 1)
            # duplicate pattern filmed once; pattern[0] filmed
            self.assertEqual(
                [p for p, _ in filmed],
                ["push_in", "high_crane"])
            # critic received configured vlm settings
            self.assertEqual(seen_cfg.get("vlm_model"),
                             "test-vlm")
            self.assertEqual(shot["ai_capture_pass_winner"], 1)
            self.assertEqual(shot["ai_camera_preset"],
                             "high_crane")
            self.assertEqual(shot["ai_capture_pass_planned"], 3)
            self.assertEqual(shot["ai_capture_pass_executed"], 2)
            # loser deleted, winner kept
            self.assertFalse(pathlib.Path(filmed[0][1]).exists())
            self.assertTrue(pathlib.Path(filmed[1][1]).exists())
            ft = vplan["film_timings"]
            self.assertEqual(ft["capture_passes_planned"], 3)
            self.assertEqual(ft["capture_passes_executed"], 2)
            self.assertIn("capture_pass_critic_s", ft)
            self.assertEqual(ft["winners"], {"shot-001": 1})


class GpuBenchTest(unittest.TestCase):
    def test_scale_bench_uploads_first(self):
        src = _src()
        self.assertIn("format=nv12,hwupload_cuda,", src)
        self.assertIn('"bench_version": 2', src)
        self.assertIn('data.get("bench_version") == 2', src)

    def test_shot_scale_and_repair_follow_bench(self):
        src = _src()
        self.assertIn(
            '_scale_gpu = _bench_block_choice()["scale"]',
            src)
        self.assertIn("scale_cuda={w}:{h}:", src)
        self.assertIn("_repair_gpu", src)
        self.assertIn("shot_scale=", src)

    def test_hwaccel_cuda_output(self):
        with mock.patch.object(
                oc, "_gpu_state",
                return_value={"nvenc": True, "reason": "t"}):
            self.assertEqual(oc._hwaccel_args(),
                             ["-hwaccel", "cuda"])
            self.assertEqual(
                oc._hwaccel_args(cuda_output=True),
                ["-hwaccel", "cuda",
                 "-hwaccel_output_format", "cuda"])

    def test_intermediate_encode_follows_bench(self):
        with mock.patch.object(
                oc, "_gpu_state",
                return_value={"nvenc": True, "reason": "t"}), \
                mock.patch.object(
                    oc, "_bench_block_choice",
                    return_value={"encode": "cpu",
                                  "scale": "cpu"}):
            self.assertEqual(oc._enc_args()[1], "libx264")
            # final stays NVENC (quality decision, logged)
            self.assertEqual(
                oc._enc_args(final=True, cfg={})[1],
                "h264_nvenc")


class AiTimingsTest(unittest.TestCase):
    def test_timing_keys_wired(self):
        src = _src()
        for key in ('_render_timings["critic"]',
                    'v_timings["film_detail"]',
                    'v_timings["ai_critic"]',
                    'timings["ai_total"]',
                    'timings["versions"]',
                    'timings["ai_master"]'):
            self.assertIn(key, src)

    def test_direction_record_carries_timings(self):
        rec = oc.build_direction_record(
            {"shots": []}, None, {}, {"single": "o.mp4"},
            {"single": {"output": "o.mp4",
                        "timings": {"ai_director": 12.0,
                                    "ai_critic": 3.0}}},
            {})
        self.assertEqual(
            rec["versions"]["single"]["timings"]
            ["ai_director"], 12.0)


if __name__ == "__main__":
    unittest.main()
