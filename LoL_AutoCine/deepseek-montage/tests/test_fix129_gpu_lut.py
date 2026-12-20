"""fix129: GPU libplacebo LUT adoption (measured 2026-12-20 on
GTX 1070 Ti: CPU lut3d 3.979s vs libplacebo normalized 2.178s
per 360 frames 1080p60, SSIM 0.9946; xfade_vulkan measured
33-35% slower than CPU xfade and covers 10/15 AI transitions,
so xfade stays CPU).

Bench-based selection with separate cache, CPU lut3d fallback
coexisting, render failure on GPU segment retries CPU segment.
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc


def _src():
    return pathlib.Path(oc.__file__).read_text(encoding="utf-8")


class LutSegmentTest(unittest.TestCase):
    def test_gpu_segment_normalized_only(self):
        seg = oc._lut_filter_segment(r"C:\luts\warm.cube", True)
        self.assertIn("libplacebo=lut=", seg)
        self.assertIn("lut_type=normalized", seg)
        self.assertIn("hwupload", seg)
        self.assertIn("hwdownload,format=yuv420p", seg)
        self.assertNotIn("lut_type=native", seg)
        self.assertNotIn("lut_type=conversion", seg)

    def test_cpu_segment_unchanged_shape(self):
        seg = oc._lut_filter_segment(r"C:\luts\warm.cube", False)
        self.assertIn("format=gbrp", seg)
        self.assertIn("lut3d=file=", seg)
        self.assertIn("interp=tetrahedral,format=yuv420p", seg)
        self.assertNotIn("libplacebo", seg)

    def test_vulkan_device_args(self):
        self.assertEqual(
            oc._vulkan_device_args(),
            ["-init_hw_device", "vulkan=vk",
             "-filter_hw_device", "vk"])

    def test_build_shot_filters_gpu_segment_opt_in(self):
        cfg = dict(oc.DEFAULT_CONFIG)
        cfg["luts"] = {"warm": "warm.cube"}
        cfg["lut_dir"] = str(
            pathlib.Path(__file__).resolve().parents[1] / "luts")
        shot = {"shot_id": "shot-001", "ai_lut": "warm",
                "ai_cinema_bar_fraction": 0.1,
                "ai_kill_effect": "none"}
        cpu = ",".join(oc._build_shot_filters(shot, cfg, 2.0, 60))
        gpu = ",".join(oc._build_shot_filters(
            shot, cfg, 2.0, 60, use_gpu_lut=True))
        self.assertIn("lut3d=file=", cpu)
        self.assertNotIn("libplacebo", cpu)
        self.assertIn("libplacebo=lut=", gpu)
        self.assertNotIn("lut3d=file=", gpu)


class LutBenchChoiceTest(unittest.TestCase):
    def setUp(self):
        oc._LUT_BENCH_STATE = None
        self.addCleanup(setattr, oc, "_LUT_BENCH_STATE", None)

    def test_env_forces_cpu(self):
        with mock.patch.object(
                oc, "_gpu_state",
                return_value={"nvenc": True, "reason": "t"}), \
                mock.patch.dict(os.environ,
                                {"MONTAGE_GPU_LUT": "0"}):
            state = oc._lut_bench_choice()
        self.assertEqual(state["lut"], "cpu")

    def test_no_nvenc_cpu(self):
        with mock.patch.object(
                oc, "_gpu_state",
                return_value={"nvenc": False, "reason": "t"}):
            state = oc._lut_bench_choice()
        self.assertEqual(state["lut"], "cpu")

    def _bench_with_times(self, cpu_s, gpu_s):
        oc._LUT_BENCH_STATE = None
        calls = []

        def fake_run(cmd, capture_output=True, timeout=120):
            calls.append(cmd)
            joined = " ".join(str(c) for c in cmd)
            delay = gpu_s if "libplacebo" in joined else cpu_s
            if delay is None:
                return mock.Mock(returncode=1)
            # encode the fake duration via monotonic patch below
            fake_run.delay = delay
            return mock.Mock(returncode=0)

        times = iter([0.0, cpu_s or 0.0, 0.0, gpu_s or 0.0])
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(
                    oc, "_gpu_state",
                    return_value={"nvenc": True, "reason": "t"}), \
                mock.patch.object(
                    oc, "_lut_bench_cache_path",
                    return_value=pathlib.Path(td) / "lut.json"), \
                mock.patch.object(oc.subprocess, "run", fake_run), \
                mock.patch.object(
                    oc.time, "monotonic",
                    side_effect=lambda: next(times)), \
                mock.patch.dict(os.environ,
                                {"MONTAGE_GPU_BENCH": "1",
                                 "MONTAGE_GPU_LUT": "1"}):
            return oc._lut_bench_choice(), calls

    def test_gpu_picked_when_10pct_faster(self):
        state, calls = self._bench_with_times(4.0, 2.2)
        self.assertEqual(state["lut"], "gpu")
        self.assertEqual(state["lut_s"],
                         {"gpu": 2.2, "cpu": 4.0})
        self.assertTrue(any("libplacebo" in " ".join(
            str(c) for c in cmd) for cmd in calls))
        self.assertTrue(any("-init_hw_device" in cmd
                            for cmd in calls))

    def test_cpu_kept_when_gpu_not_enough_faster(self):
        state, _ = self._bench_with_times(4.0, 3.8)
        self.assertEqual(state["lut"], "cpu")

    def test_cpu_kept_when_gpu_bench_fails(self):
        state, _ = self._bench_with_times(4.0, None)
        self.assertEqual(state["lut"], "cpu")
        self.assertIsNone(state["lut_s"]["gpu"])


class LutWiringTest(unittest.TestCase):
    def test_shot_base_wiring_and_fallback(self):
        src = _src()
        self.assertIn('_lut_bench_choice()["lut"] == "gpu"', src)
        self.assertIn("[GPU-LUT] libplacebo failed", src)
        self.assertIn("CPU lut3d fallback", src)
        self.assertIn("[GPU-BENCH] measured lut=", src)
        self.assertIn("[GPU-BENCH] cached lut=", src)
        # encode/scale bench contract untouched
        self.assertIn('"bench_version": 2', src)
        # xfade stays CPU: no vulkan xfade in production code
        self.assertNotIn("xfade_vulkan=transition", src)


if __name__ == "__main__":
    unittest.main()
