"""fix68: recording variant trial (A-F) + session adoption.

PC 2026-12-15 09:22: enforce=false take measured 3.30s /
41 frames for a 2.52s request (12.4 effective fps); the
circuit breaker then abandoned game-side recording for the
whole session.  Variants are now tried in order on the
same shot and the best probe-passing one is adopted.
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from montage_studio import game_recording as gr
from montage_studio import live_capture as lc


class VariantRequestTest(unittest.TestCase):
    def test_variant_bodies(self):
        a, b, c = gr.RECORDING_VARIANTS[1:4]
        req_a = gr.build_recording_request(
            "x.webm", 10.0, 12.52, fps=a["fps"],
            enforce_frame_rate=a["enforce_frame_rate"],
            lossless=a["lossless"])
        self.assertNotIn("framesPerSecond", req_a)
        self.assertFalse(req_a["enforceFrameRate"])
        self.assertFalse(req_a["lossless"])
        req_b = gr.build_recording_request(
            "x.webm", 10.0, 12.52, fps=b["fps"],
            enforce_frame_rate=b["enforce_frame_rate"],
            lossless=b["lossless"])
        self.assertEqual(req_b["framesPerSecond"], 60.0)
        self.assertFalse(req_b["lossless"])
        req_c = gr.build_recording_request(
            "x.webm", 10.0, 12.52, fps=c["fps"],
            enforce_frame_rate=c["enforce_frame_rate"],
            lossless=c["lossless"])
        self.assertEqual(req_c["framesPerSecond"], 30.0)
        self.assertFalse(req_c["lossless"])

    def test_experiment_env_axes(self):
        exp = gr.recording_experiment(
            {"MONTAGE_RECORDING_NO_FPS": "1",
             "MONTAGE_RECORDING_LOSSLESS": "0"})
        self.assertIsNone(exp["fps"])
        self.assertFalse(exp["lossless"])
        self.assertIn("no-framesPerSecond", exp["label"])
        self.assertIn("no-framesPerSecond", exp["label"])

    def test_session_sends_variant(self):
        posts = []

        class Api:
            def get(self, path):
                return {"recording": False}

            def set_playback(self, **kw):
                posts.append(("play", kw))

            def post(self, path, body):
                posts.append(("post", dict(body)))
                return {}

        session = gr.GameRecordingSession(
            Api(), env={"MONTAGE_GAME_RECORDING": "1"},
            variant=gr.RECORDING_VARIANTS[1])
        self.assertTrue(session.start("x.webm", 10.0, 12.52))
        body = [b for kind, b in posts if kind == "post"][0]
        self.assertNotIn("framesPerSecond", body)
        self.assertFalse(body["lossless"])
        self.assertEqual(
            session.diagnostics["recording_variant"],
            "variant_a_no_fps_lossless_off")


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


class ProbeGateTest(unittest.TestCase):
    def test_0922_take_fails_effective_fps(self):
        # 2.52s requested, 3.30s / 41 frames returned.
        with self.assertRaises(gr.GameRecordingProbeError) as cm:
            gr.probe_game_recording(
                "x.webm", "ffprobe", expected_seconds=2.52,
                runner=_probe_runner(41, 3.30, rate="12/1"))
        self.assertAlmostEqual(
            cm.exception.evidence["effective_fps"], 12.42,
            places=1)

    def test_low_fps_fails_even_within_ratio(self):
        # Duration ratio fine but only 20 effective fps.
        with self.assertRaises(gr.GameRecordingProbeError):
            gr.probe_game_recording(
                "x.webm", "ffprobe", expected_seconds=6.0,
                runner=_probe_runner(120, 6.0, rate="20/1"))

    def test_35fps_passes_not_preferred(self):
        ev = gr.probe_game_recording(
            "x.webm", "ffprobe", expected_seconds=6.0,
            runner=_probe_runner(210, 6.0, rate="35/1"))
        verdict = gr.probe_verdict(ev)
        self.assertTrue(verdict["passed"])
        self.assertFalse(verdict["preferred"])

    def test_60fps_preferred(self):
        ev = gr.probe_game_recording(
            "x.webm", "ffprobe", expected_seconds=6.0,
            runner=_probe_runner(360, 6.0))
        self.assertTrue(gr.probe_verdict(ev)["preferred"])


class SelectorTest(unittest.TestCase):
    def test_order_and_adoption(self):
        sel = gr.RecordingVariantSelector()
        self.assertEqual(
            [v["name"] for v in sel.variants_to_try()],
            [v["name"] for v in gr.RECORDING_VARIANTS])
        sel.record_trial(
            gr.RECORDING_VARIANTS[0],
            evidence={"effective_fps": 35.0,
                      "duration_ratio": 1.0})
        self.assertIsNone(sel.adopted)  # not preferred yet
        self.assertEqual(sel.best_passing[1], 35.0)
        sel.record_trial(
            gr.RECORDING_VARIANTS[1],
            evidence={"effective_fps": 60.0,
                      "duration_ratio": 1.0})
        self.assertEqual(sel.adopted,
                         "variant_a_no_fps_lossless_off")
        # Adopted first, rest as fallback.
        self.assertEqual(sel.variants_to_try()[0]["name"],
                         sel.adopted)

    def test_exhausted_only_when_none_pass(self):
        sel = gr.RecordingVariantSelector()
        for v in gr.RECORDING_VARIANTS:
            sel.record_trial(v, error=RuntimeError("x"))
        self.assertTrue(sel.mark_exhausted())
        self.assertEqual(sel.variants_to_try(), [])


def _fake_once_factory(outcomes, calls):
    """outcomes: variant name -> effective fps or Exception."""
    def fake(api, player, tpl, req, raw, stop, progress,
             ffmpeg, ffprobe, **kw):
        variant = kw["variant"]
        calls.append(variant["name"])
        outcome = outcomes[variant["name"]]
        if isinstance(outcome, Exception):
            raise outcome
        raw.write_bytes(variant["name"].encode())
        raw.with_suffix(".wav").write_bytes(b"wav")
        return {"game_recording": {
            "status": "used",
            "probe": {"effective_fps": outcome,
                      "duration_ratio": 1.0,
                      "frames": 100, "duration": 2.52}}}
    return fake


class WrapperTrialTest(unittest.TestCase):
    def _run(self, outcomes, selector=None):
        calls = []
        req = SimpleNamespace(shot_id="shot-001")
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "shot-001-capture.mp4"
            with mock.patch.object(
                    lc, "_record_game_side_once",
                    _fake_once_factory(outcomes, calls)), \
                    mock.patch.object(
                        lc, "_restore_manual_camera",
                        lambda *a: None):
                info = lc._record_game_side(
                    None, None, None, req, raw, None,
                    lambda _s: None, "ffmpeg", "ffprobe",
                    variant_selector=selector)
            kept = raw.read_bytes().decode()
            leftovers = [p.name for p in Path(td).iterdir()
                         if "variant-" in p.name]
        return info, calls, kept, leftovers

    def test_first_failure_tries_next_variant(self):
        # Main (external) fails, A passes preferred:
        # session adopts A, rest never tried.
        sel = gr.RecordingVariantSelector()
        err = lc.PlanError("実効fpsが低すぎます: 12.4fps")
        err.evidence = {"effective_fps": 12.4,
                        "duration_ratio": 1.31}
        info, calls, kept, leftovers = self._run(
            {"variant_main_external_capture_framecap": err,
             "variant_a_no_fps_lossless_off": 60.0}, sel)
        self.assertEqual(calls, [
            "variant_main_external_capture_framecap",
            "variant_a_no_fps_lossless_off"])
        self.assertEqual(sel.adopted,
                         "variant_a_no_fps_lossless_off")
        self.assertFalse(sel.exhausted)
        self.assertEqual(kept, "variant_a_no_fps_lossless_off")
        self.assertEqual(leftovers, [])

    def test_best_passing_wins_over_first_passing(self):
        # Main passes at 35, A fails, B passes at 45,
        # C/D/F fail: best (B) take is kept and adopted.
        sel = gr.RecordingVariantSelector()
        info, calls, kept, leftovers = self._run(
            {"variant_main_external_capture_framecap": 35.0,
             "variant_a_no_fps_lossless_off":
                 lc.PlanError("長さが違います"),
             "variant_b_fps60_lossless_off": 45.0,
             "variant_c_fps30_lossless_off":
                 lc.PlanError("不合格"),
             "variant_d_720p_no_fps_lossless_off":
                 lc.PlanError("不合格"),
             "variant_f_framecap60_lossless_off":
                 lc.PlanError("不合格")}, sel)
        self.assertEqual(len(calls), 6)
        self.assertEqual(sel.adopted,
                         "variant_b_fps60_lossless_off")
        self.assertEqual(kept, "variant_b_fps60_lossless_off")
        self.assertEqual(leftovers, [])

    def test_adopted_variant_not_retried_for_better(self):
        sel = gr.RecordingVariantSelector()
        sel.adopt("variant_main_external_capture_framecap")
        info, calls, kept, _ = self._run(
            {"variant_main_external_capture_framecap": 35.0},
            sel)
        self.assertEqual(
            calls,
            ["variant_main_external_capture_framecap"])

    def test_all_fail_exhausts_and_raises(self):
        sel = gr.RecordingVariantSelector()
        outcomes = {v["name"]: lc.PlanError("不合格")
                    for v in gr.RECORDING_VARIANTS}
        with self.assertRaises(lc.PlanError) as cm:
            self._run(outcomes, sel)
        self.assertTrue(sel.exhausted)
        diag = cm.exception.game_recording_diagnostics
        self.assertEqual(diag["status"], "all_variants_failed")
        self.assertEqual(
            len(diag["variant_selector"]["trials"]), 6)

    def test_camera_qa_aborts_without_counting(self):
        sel = gr.RecordingVariantSelector()
        err = lc.PlanError("camera qa_failed")
        err.camera_qa = {"status": "qa_failed"}
        with self.assertRaises(lc.PlanError):
            self._run(
                {"variant_main_external_capture_framecap":
                 err}, sel)
        self.assertEqual(sel.trials, [])
        self.assertFalse(sel.exhausted)


class DiagnosticsVariantsTest(unittest.TestCase):
    def test_diagnostics_reports_variant_probes(self):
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
                    ffmpeg="ffmpeg", ffprobe="ffprobe")
            names = [c["name"] for c in report["conditions"]]
            self.assertEqual(names, [
                "variant_main_external_capture_framecap",
                "variant_a_no_fps_lossless_off",
                "variant_b_fps60_lossless_off",
                "variant_c_fps30_lossless_off",
                "variant_d_720p_no_fps_lossless_off",
                "variant_f_framecap60_lossless_off"])
            for entry in report["conditions"]:
                for key in ("probe", "duration", "nb_frames",
                            "duration_ratio", "effective_fps",
                            "probe_passed", "preferred",
                            "frame_intervals", "duplicate_qa"):
                    self.assertIn(key, entry)
            self.assertIn("best_variant", report)
            saved = json.loads(
                Path(report["json_path"]).read_text())
            self.assertEqual(
                len(saved["conditions"]), 6)


if __name__ == "__main__":
    unittest.main()
