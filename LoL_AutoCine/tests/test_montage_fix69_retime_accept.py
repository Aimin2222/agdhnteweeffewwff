"""fix69: retime-accept band for game-side recording.

PC 2026-12-15 09:40 (2.52s request): variant A 89 frames /
1.95s (45.6 effective fps, ratio 0.77), B 92 frames / 2.63s
(ratio 1.05), C 48 frames (ratio 1.31).  A/B were smooth
enough but the 1.00+/-0.02 gate discarded everything and
conventional filming shipped 35% duplicates.  Pass is now
effective fps >= 30 and duration_ratio in [0.70, 1.15],
retimed by 1/ratio to the expected duration; C still fails.
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import game_recording as gr

EXPECTED = 2.52
# (frames, duration) measured on the PC at 09:40.
A = (89, 1.95)
B = (92, 2.63)
C = (48, EXPECTED * 1.31)


def _probe_runner(frames, duration, rate="60/1"):
    def run(argv, **kw):
        stream = {"codec_name": "vp9", "width": 1920,
                  "height": 1080, "avg_frame_rate": rate,
                  "r_frame_rate": rate, "time_base": "1/1000",
                  "nb_frames": str(frames),
                  "nb_read_frames": str(frames)}
        payload = {"streams": [stream],
                   "format": {"duration": str(duration)}}
        return mock.Mock(returncode=0,
                         stdout=json.dumps(payload), stderr="")
    return run


def _probe(frames, duration):
    return gr.probe_game_recording(
        "x.webm", "ffprobe", expected_seconds=EXPECTED,
        runner=_probe_runner(frames, duration))


class AcceptBandTest(unittest.TestCase):
    def test_band_edges(self):
        for ratio, ok in ((0.69, False), (0.70, True),
                          (0.77, True), (1.0, True),
                          (1.05, True), (1.15, True),
                          (1.16, False), (1.31, False),
                          (4.2, False), (None, False)):
            self.assertEqual(
                gr.duration_ratio_acceptable(ratio), ok, ratio)

    def test_retime_factor_is_inverse_ratio(self):
        self.assertAlmostEqual(
            gr.retime_factor_for(1.95 / EXPECTED),
            EXPECTED / 1.95)
        self.assertAlmostEqual(
            gr.retime_factor_for(2.63 / EXPECTED),
            EXPECTED / 2.63)
        self.assertIsNone(gr.retime_factor_for(1.31))
        self.assertIsNone(gr.retime_factor_for(None))


class ProbeRetimAcceptTest(unittest.TestCase):
    def test_variant_a_accepted_with_retime(self):
        ev = _probe(*A)
        self.assertTrue(ev["duration_ratio_acceptable"])
        self.assertFalse(ev["duration_ratio_within_tolerance"])
        self.assertTrue(ev["retime_required"])
        self.assertTrue(ev["retime_eligible"])
        self.assertAlmostEqual(ev["effective_fps"], 45.6,
                               places=1)
        # Retime lands exactly on the expected duration.
        self.assertAlmostEqual(
            ev["duration"] * ev["retime_factor"], EXPECTED)
        verdict = gr.probe_verdict(ev)
        self.assertTrue(verdict["passed"])
        self.assertFalse(verdict["preferred"])  # 45.6 < 50
        self.assertTrue(verdict["retime_required"])
        self.assertAlmostEqual(verdict["retime_factor"],
                               EXPECTED / 1.95)

    def test_variant_b_accepted_with_retime(self):
        ev = _probe(*B)
        self.assertTrue(ev["retime_required"])
        self.assertAlmostEqual(
            ev["duration"] * ev["retime_factor"], EXPECTED)
        self.assertTrue(gr.probe_verdict(ev)["passed"])

    def test_variant_c_still_discarded(self):
        with self.assertRaises(gr.GameRecordingProbeError) as cm:
            _probe(*C)
        ev = cm.exception.evidence
        self.assertAlmostEqual(ev["duration_ratio"], 1.31,
                               places=2)
        self.assertFalse(ev["duration_ratio_acceptable"])
        self.assertIsNone(ev["retime_factor"])
        self.assertTrue(ev["deterministic_failure"])
        self.assertFalse(gr.probe_verdict(ev)["passed"])
        self.assertEqual(
            gr.classify_game_recording_failure(cm.exception),
            "duration_ratio_mismatch")

    def test_low_effective_fps_still_fails_in_band(self):
        # Ratio 1.0 but only 20 effective fps.
        with self.assertRaises(gr.GameRecordingProbeError):
            gr.probe_game_recording(
                "x.webm", "ffprobe", expected_seconds=6.0,
                runner=_probe_runner(120, 6.0, rate="20/1"))

    def test_exact_take_needs_no_retime(self):
        ev = gr.probe_game_recording(
            "x.webm", "ffprobe", expected_seconds=6.0,
            runner=_probe_runner(360, 6.0))
        self.assertFalse(ev["retime_required"])
        self.assertAlmostEqual(ev["retime_factor"], 1.0)
        self.assertTrue(gr.probe_verdict(ev)["preferred"])

    def test_classify_accepted_ratio_not_mismatch(self):
        err = gr.GameRecordingProbeError(
            "実効fpsが低すぎます",
            evidence={"duration_ratio": 0.77})
        self.assertNotEqual(
            gr.classify_game_recording_failure(err),
            "duration_ratio_mismatch")


class RetimeEligibleTest(unittest.TestCase):
    def test_0940_shapes(self):
        for frames, duration, ok in (A + (True,), B + (True,),
                                     C + (False,)):
            ev = {"frames": frames, "duration": duration,
                  "expected_seconds": EXPECTED,
                  "expected_frames": EXPECTED * 60}
            self.assertEqual(gr.retime_eligible(ev), ok, ev)


class SelectorBestTest(unittest.TestCase):
    def test_best_is_highest_effective_fps(self):
        # A (45.6fps) beats B (35fps); C fails the band.
        sel = gr.RecordingVariantSelector()
        for variant, (frames, duration) in zip(
                gr.RECORDING_VARIANTS[1:], (A, B, C)):
            sel.record_trial(variant, evidence={
                "effective_fps": frames / duration,
                "duration_ratio": duration / EXPECTED})
        self.assertEqual(sel.adopt_best(),
                         "variant_a_no_fps_lossless_off")
        trials = sel.diagnostics["trials"]
        self.assertTrue(trials[0]["passed"])
        self.assertTrue(trials[1]["passed"])
        self.assertFalse(trials[2]["passed"])
        self.assertAlmostEqual(trials[0]["retime_factor"],
                               EXPECTED / 1.95)
        self.assertEqual(
            sel.diagnostics["duration_ratio_accept_min"], 0.70)
        self.assertEqual(
            sel.diagnostics["duration_ratio_accept_max"], 1.15)


class ConvertRetimeTest(unittest.TestCase):
    def test_convert_args_setpts_factor(self):
        factor = EXPECTED / 1.95
        args = gr.convert_args(
            "ffmpeg", "a.webm", "b.mp4", retime=True,
            retime_factor=factor)
        vf = args[args.index("-vf") + 1]
        self.assertEqual(
            vf, f"setpts=(PTS-STARTPTS)*{factor:.6f}")
        self.assertIn("passthrough", args)

    def test_convert_args_no_retime_passthrough(self):
        args = gr.convert_args("ffmpeg", "a.webm", "b.mp4")
        self.assertEqual(args[args.index("-vf") + 1],
                         "setpts=PTS-STARTPTS")

    def test_convert_args_refuses_out_of_band_factor(self):
        # Factor for ratio 1.31 / 4.2 must never convert.
        for factor in (1.0 / 1.31, 1.0 / 4.2, 2.0):
            with self.assertRaises(ValueError):
                gr.convert_args(
                    "ffmpeg", "a.webm", "b.mp4", retime=True,
                    retime_factor=factor)

    @unittest.skipUnless(shutil.which("ffmpeg")
                         and shutil.which("ffprobe"),
                         "ffmpeg/ffprobe required")
    def test_real_convert_restores_expected_duration(self):
        # 89 frames at 45.6fps = 1.95s, retimed to 2.52s.
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "take.webm"
            dst = Path(tmp) / "take.mp4"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "error", "-y",
                 "-f", "lavfi", "-i",
                 "testsrc2=size=1920x1080:rate=456/10:"
                 "duration=1.95",
                 "-c:v", "libvpx-vp9", "-b:v", "2M",
                 "-pix_fmt", "yuv420p", str(src)],
                check=True, capture_output=True, timeout=300)
            ev = gr.probe_game_recording(
                src, "ffprobe", expected_seconds=EXPECTED)
            self.assertTrue(ev["retime_required"])
            diag = {}
            gr.convert_game_recording(
                "ffmpeg", src, dst, retime=True,
                retime_factor=ev["retime_factor"],
                diagnostics=diag, encoder="cpu")
            self.assertTrue(diag["retime"])
            self.assertAlmostEqual(diag["retime_factor"],
                                   ev["retime_factor"])
            out = gr.probe_game_recording(
                dst, "ffprobe", expected_seconds=EXPECTED)
            self.assertAlmostEqual(out["duration"], EXPECTED,
                                   delta=0.1)
            self.assertFalse(out["retime_required"])


class ScoreBandTest(unittest.TestCase):
    def test_score_uses_accept_band(self):
        score = gr.score_game_recording_take(
            frames=89, fps=45.6, width=1920, height=1080,
            duration=1.95, expected_seconds=EXPECTED,
            retime_applied=True)
        self.assertNotIn("duration_ratio", score["failures"])
        self.assertNotIn("duration", score["failures"])
        bad = gr.score_game_recording_take(
            frames=48, fps=14.5, width=1920, height=1080,
            duration=EXPECTED * 1.31,
            expected_seconds=EXPECTED)
        self.assertIn("duration_ratio", bad["failures"])


class VariantDEFTest(unittest.TestCase):
    def test_variant_definitions(self):
        variants = {v["name"]: v for v in gr.RECORDING_VARIANTS}
        self.assertEqual(len(variants), 6)
        # Gemini: lossless=false fixed, h264 preferred.
        self.assertTrue(all(not v["lossless"]
                            for v in variants.values()))
        self.assertTrue(all(v["codec"] == "h264"
                            for v in variants.values()))
        d = variants["variant_d_720p_no_fps_lossless_off"]
        self.assertEqual((d["width"], d["height"]), (1280, 720))
        req = gr.build_recording_request(
            "x.webm", 10.0, 12.52, fps=d["fps"],
            width=d["width"], height=d["height"],
            codec=d["codec"], lossless=d["lossless"])
        self.assertEqual((req["width"], req["height"]),
                         (1280, 720))
        self.assertNotIn("variant_e_half_speed_lossless_off",
                         variants)  # Aimin: half-speed rejected
        main = gr.RECORDING_VARIANTS[0]
        self.assertEqual(
            main["name"],
            "variant_main_external_capture_framecap")
        self.assertTrue(main["external_capture"])
        self.assertTrue(main["frame_cap"])
        f = variants["variant_f_framecap60_lossless_off"]
        self.assertTrue(f["frame_cap"])

    def test_external_capture_args_gdigrab_nvenc(self):
        args = gr.external_capture_args(
            "ffmpeg", "out.mp4", 4.02,
            encode_args=["-c:v", "h264_nvenc", "-cq", "16"])
        joined = " ".join(args)
        self.assertIn("-f gdigrab", joined)
        self.assertIn(
            "title=League of Legends (TM) Client", joined)
        self.assertIn("h264_nvenc", joined)
        self.assertIn("scale=1920:1080", joined)
        self.assertNotIn("replaySpeed", joined)

    def test_record_external_capture_fake_popen(self):
        calls = []

        class Api:
            def seek(self, t):
                calls.append(("seek", t))

            def set_playback(self, **kw):
                calls.append(("play", kw))

        class Proc:
            stderr = None

            def poll(self):
                return None

            def communicate(self, input=None, timeout=None):
                calls.append(("stop", input))
                return (b"", b"")

            def kill(self):
                pass

        def fake_popen(args, **kw):
            calls.append(("popen", args))
            Path(args[-1]).write_bytes(b"x" * 100)
            return Proc()

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "game.cfg"
            original = "[General]\nFrameCap=144\n"
            cfg.write_text(original)
            diag = gr.record_external_capture(
                Api(), "ffmpeg", str(Path(td) / "cap.mp4"),
                10.0, 12.52,
                env={"MONTAGE_GAME_CFG": str(cfg)},
                popen=fake_popen, sleep=lambda _s: None,
                game_audio=False)
            # fix70: ddagrab is the main backend now.
            self.assertEqual(diag["capture_method"],
                             "external_ffmpeg_ddagrab")
            self.assertEqual(diag["camera_control"],
                             "replay_api_sequence_bulk")
            self.assertTrue(diag["frame_cap"]["restored"])
            self.assertEqual(cfg.read_text(), original)
            self.assertIn("play_offset_seconds", diag)
            plays = [c for c in calls if c[0] == "play"]
            self.assertEqual(plays[0][1]["paused"], True)
            self.assertEqual(plays[1][1]["paused"], False)

    def test_variant_d_720p_probe_and_scale(self):
        ev = gr.probe_game_recording(
            "x.webm", "ffprobe", expected_seconds=EXPECTED,
            width=1280, height=720,
            runner=_probe_runner(140, 2.60, rate="54/1")
            if False else _probe_runner_720(140, 2.60))
        self.assertTrue(gr.probe_verdict(ev)["preferred"])
        args = gr.convert_args(
            "ffmpeg", "a.webm", "b.mp4", retime=True,
            retime_factor=ev["retime_factor"],
            trim_start_seconds=0.75,
            trim_duration_seconds=EXPECTED,
            scale_width=1920, scale_height=1080)
        vf = args[args.index("-vf") + 1]
        self.assertIn("trim=start=0.750000:end=3.270000", vf)
        self.assertIn("scale=1920:1080:flags=lanczos", vf)

    def test_preroll_window_clamps_at_zero(self):
        self.assertEqual(gr.preroll_window(10.0, 12.52),
                         (9.25, 13.27, 0.75, 0.75))
        start, end, pre, post = gr.preroll_window(0.3, 2.82)
        self.assertEqual((start, pre), (0.0, 0.3))
        self.assertAlmostEqual(end, 3.57)

    def test_frame_cap_cfg_apply_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "game.cfg"
            original = ("[General]\nFrameCap=144\n"
                        "EnableReplayApi=1\n[Video]\nWidth=1920\n")
            cfg.write_text(original)
            backup = gr.apply_frame_cap_cfg(str(cfg))
            text = cfg.read_text()
            self.assertIn("FrameCap=60", text)
            self.assertIn("WaitForVerticalSync=0", text)
            self.assertIn("EnableReplayApi=1", text)
            self.assertIn("Width=1920", text)
            self.assertTrue(
                gr.restore_game_cfg(str(cfg), backup))
            self.assertEqual(cfg.read_text(), original)

    def test_session_frame_cap_and_h264_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "game.cfg"
            original = "[General]\nFrameCap=144\n"
            cfg.write_text(original)
            posts = []

            class Api:
                def get(self, path):
                    return {"recording": False}

                def set_playback(self, **kw):
                    pass

                def post(self, path, body):
                    posts.append(dict(body))
                    if body.get("codec") == "h264":
                        raise RuntimeError("codec refused")
                    return {}

            variant = gr.RECORDING_VARIANTS[-1]
            session = gr.GameRecordingSession(
                Api(),
                env={"MONTAGE_GAME_RECORDING": "1",
                     "MONTAGE_GAME_CFG": str(cfg)},
                variant=variant)
            self.assertTrue(session.start("x.webm", 10.0, 12.52))
            self.assertIn("FrameCap=60", cfg.read_text())
            self.assertEqual(session.diagnostics["codec_used"],
                             "webm")
            self.assertIn("codec_fallback",
                          session.diagnostics)
            self.assertTrue(session.stop())
            self.assertEqual(cfg.read_text(), original)
            self.assertTrue(
                session.diagnostics["frame_cap"]["restored"])


def _probe_runner_720(frames, duration):
    def run(argv, **kw):
        stream = {"codec_name": "h264", "width": 1280,
                  "height": 720, "avg_frame_rate": "54/1",
                  "r_frame_rate": "54/1", "time_base": "1/1000",
                  "nb_frames": str(frames),
                  "nb_read_frames": str(frames)}
        payload = {"streams": [stream],
                   "format": {"duration": str(duration)}}
        return mock.Mock(returncode=0,
                         stdout=json.dumps(payload), stderr="")
    return run


class DiagnosticsRetimeTest(unittest.TestCase):
    def test_diagnostics_json_carries_retime(self):
        # (frames, duration at 2.52s window, expected_ratio)
        shapes = iter((
            (140, EXPECTED, 1.0),    # main external, 55fps
            A + (1.0,), B + (1.0,), C + (1.0,),
            (104, 2.60, 1.0),        # D 720p, 40fps
            (100, EXPECTED, 1.0)))   # F FrameCap

        class Api:
            def seek(self, t):
                pass

        def fake_record(api, *args, **kw):
            # game: (clip,start,end); external:
            # (ffmpeg,clip,start,end)
            clip = args[1] if len(args) == 4 else args[0]
            Path(clip).write_bytes(b"x" * 10)
            return {"playback_slope": {"slope": 1.0},
                    "request": {}, "codec_used": "webm"}

        def fake_probe(clip, ffprobe, *, expected_seconds,
                       fps=60, width=1920, height=1080,
                       expected_ratio=1.0,
                       measure_frame_intervals=False,
                       trim_accept=False):
            frames, duration, exp_ratio = next(shapes)
            scale = expected_seconds / EXPECTED
            ev = {"duration": duration * scale,
                  "frames": int(frames * scale),
                  "nb_frames": int(frames * scale),
                  "effective_fps": frames / duration,
                  "duration_ratio": duration / EXPECTED,
                  "duration_ratio_normalized":
                      duration / EXPECTED / exp_ratio,
                  "expected_ratio": exp_ratio,
                  "duration_ratio_diagnosis": {},
                  "frame_intervals": None}
            if not gr.duration_ratio_acceptable(
                    ev["duration_ratio_normalized"]):
                raise gr.GameRecordingProbeError(
                    "長さが違います（duration_ratio異常）",
                    evidence=ev)
            return ev

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(gr, "record_game_take",
                                   fake_record), \
                    mock.patch.object(
                        gr, "record_external_capture",
                        fake_record), \
                    mock.patch.object(gr, "probe_game_recording",
                                      fake_probe):
                report = gr.run_recording_diagnostics(
                    Api(), td, 10.0, 12.52,
                    ffmpeg="ffmpeg", ffprobe="ffprobe")
            entries = {c["name"]: c
                       for c in report["conditions"]}
            self.assertEqual(len(entries), 6)
            a = entries["variant_a_no_fps_lossless_off"]
            self.assertTrue(a["probe_passed"])
            self.assertTrue(a["retime_required"])
            self.assertAlmostEqual(a["retime_factor"],
                                   EXPECTED / 1.95)
            self.assertEqual(a["preroll_seconds"], 0.75)
            c = entries["variant_c_fps30_lossless_off"]
            self.assertFalse(c["probe_passed"])
            self.assertIsNone(c["retime_factor"])
            main = entries[
                "variant_main_external_capture_framecap"]
            self.assertTrue(main["probe_passed"])
            self.assertTrue(main["preferred"])
            self.assertEqual(
                report["best_variant"],
                "variant_main_external_capture_framecap")
            self.assertEqual(
                report["duration_ratio_accept_min"], 0.70)
            self.assertIn("0.70〜1.15", report["summary_ja"])
            saved = json.loads(
                Path(report["json_path"]).read_text())
            self.assertEqual(saved["best_variant"],
                             report["best_variant"])


if __name__ == "__main__":
    unittest.main()
