"""fix67: enforceFrameRate=false default, native fps passthrough."""
import json
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import game_recording as gr
from montage_studio import production_render as pr


class EnforceDefaultTest(unittest.TestCase):
    def test_experiment_default_enforce_false(self):
        exp = gr.recording_experiment({})
        self.assertFalse(exp["enforce_frame_rate"])
        self.assertEqual(exp["label"], "official_baseline")

    def test_env_reenables_enforce(self):
        exp = gr.recording_experiment(
            {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE": "1"})
        self.assertTrue(exp["enforce_frame_rate"])

    def test_request_default_enforce_false_no_speed(self):
        req = gr.build_recording_request("x.webm", 10.0, 16.0)
        self.assertFalse(req["enforceFrameRate"])
        self.assertNotIn("replaySpeed", req)
        self.assertNotIn("width", req)

    def test_diagnostic_conditions_maintained(self):
        # fix69: diagnostic conditions are recording
        # variants A-F.
        conds = dict(gr.RECORDING_DIAGNOSTIC_CONDITIONS)
        self.assertEqual(
            list(conds),
            ["variant_main_external_capture_framecap",
             "variant_a_no_fps_lossless_off",
             "variant_b_fps60_lossless_off",
             "variant_c_fps30_lossless_off",
             "variant_d_720p_no_fps_lossless_off",
             "variant_f_framecap60_lossless_off"])
        a = gr.recording_experiment(
            conds["variant_a_no_fps_lossless_off"])
        self.assertIsNone(a["fps"])
        self.assertFalse(a["lossless"])
        self.assertFalse(a["enforce_frame_rate"])
        b = gr.recording_experiment(
            conds["variant_b_fps60_lossless_off"])
        self.assertEqual(b["fps"], 60.0)
        self.assertFalse(b["lossless"])
        c = gr.recording_experiment(
            conds["variant_c_fps30_lossless_off"])
        self.assertEqual(c["fps"], 30.0)
        self.assertFalse(c["lossless"])  # Gemini: fixed off
        d = gr.recording_experiment(
            conds["variant_d_720p_no_fps_lossless_off"])
        self.assertEqual((d["width"], d["height"]),
                         (1280, 720))
        main = gr.recording_experiment(
            conds["variant_main_external_capture_framecap"])
        self.assertTrue(main["external_capture"])
        self.assertTrue(main["frame_cap"])
        f = gr.recording_experiment(
            conds["variant_f_framecap60_lossless_off"])
        self.assertTrue(f["frame_cap"])

class NativePassthroughTest(unittest.TestCase):
    def test_convert_args_no_60_resample(self):
        args = gr.convert_args("ffmpeg", "in.webm", "out.mp4")
        joined = " ".join(args)
        self.assertNotIn("fps=60", joined)
        self.assertNotIn("setpts=N/", joined)
        self.assertIn("passthrough", joined)
        self.assertNotIn('"60"', joined)

    def test_normalize_no_fps60(self):
        for norm in (pr.NORMALIZE, pr.NORMALIZE_DRAFT,
                     pr.NORMALIZE_VERTICAL,
                     pr.NORMALIZE_DRAFT_VERTICAL):
            self.assertNotIn("fps=60", norm)

    def test_assemble_encode_no_r60(self):
        encode, _name, _prof = pr._assemble_encode_args(
            "ffmpeg", draft=True)
        self.assertNotIn("-r", encode)
        self.assertIn("passthrough", encode)

    def test_force_keyframes_by_seconds(self):
        args = pr._force_keyframe_args([120, 300])
        self.assertEqual(args[0], "-force_key_frames")
        self.assertIn("2.000000", args[1])
        self.assertIn("5.000000", args[1])


def _probe_runner(frames, duration, rate="144/1"):
    def run(argv, **kw):
        count = "-count_frames" in argv
        stream = {"codec_name": "vp9", "width": 1920,
                  "height": 1080, "avg_frame_rate": rate,
                  "r_frame_rate": rate, "time_base": "1/1000",
                  "nb_frames": str(frames)}
        if count:
            stream["nb_read_frames"] = str(frames)
        payload = {"streams": [stream],
                   "format": {"duration": str(duration)}}
        return mock.Mock(returncode=0,
                         stdout=json.dumps(payload), stderr="")
    return run


class ProbeNativeTest(unittest.TestCase):
    def test_vfr_144fps_passes(self):
        # 6s at native 144fps: frames != 360, rate != 60
        ev = gr.probe_game_recording(
            "x.webm", "ffprobe", expected_seconds=6.0,
            runner=_probe_runner(864, 6.0))
        self.assertEqual(ev["nb_frames"], 864)
        self.assertAlmostEqual(ev["effective_fps"], 144.0)

    def test_stretched_duration_still_rejected(self):
        with self.assertRaises(gr.GameRecordingProbeError):
            gr.probe_game_recording(
                "x.webm", "ffprobe", expected_seconds=6.0,
                runner=_probe_runner(864, 31.0))

    def test_slideshow_rejected(self):
        with self.assertRaises(gr.GameRecordingProbeError):
            gr.probe_game_recording(
                "x.webm", "ffprobe", expected_seconds=6.0,
                runner=_probe_runner(60, 6.0, rate="10/1"))


class DiagnosticsJsonTest(unittest.TestCase):
    def test_probe_fields_always_present(self):
        import tempfile

        class Api:
            def seek(self, t):
                pass

        def fake_record(api, clip, start, end, **kw):
            Path(clip).write_bytes(b"x" * 10)
            return {"playback_slope": {"slope": 1.0},
                    "request": {}}

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(gr, "record_game_take",
                                   fake_record):
                report = gr.run_recording_diagnostics(
                    Api(), td, 10.0, 16.0,
                    ffmpeg="ffmpeg", ffprobe="ffprobe",
                    conditions=[("variant_b_fps60_lossless_off",
                                 {"MONTAGE_RECORDING_"
                                  "ENFORCE_FRAME_RATE": "0",
                                  "MONTAGE_RECORDING_LOSSLESS": "0"})])
            entry = report["conditions"][0]
            for key in ("probe", "duration", "nb_frames",
                        "duration_ratio", "frame_intervals",
                        "duplicate_qa", "duplicate_ratio"):
                self.assertIn(key, entry)
            saved = json.loads(
                Path(report["json_path"]).read_text())
            self.assertIn("nb_frames",
                          saved["conditions"][0])


if __name__ == "__main__":
    unittest.main()
