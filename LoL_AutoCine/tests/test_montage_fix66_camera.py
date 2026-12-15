"""fix66 camera: send throttle, spring/kinematic smoothing,
duplicate >20% gate, game-recording 5.22x diagnosis.

Evidence: research/review-2357-{gemini,qwen}.md -- effective
10-42fps, duplicates 34-82%, direction reversals 40-100%,
game recording discarded at 5.22x.
"""
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import live_capture
from montage_studio.camera_diagnostics import (
    TAKE_DUPLICATE_REJECT_RATIO, build_report,
    duplicate_gate_verdict)
from montage_studio.camera_solver import (
    kinematic_stats, limit_kinematics, smooth_target_path,
    solve_camera, spring_smooth)
from montage_studio.game_recording import (
    GameRecordingProbeError, duration_ratio_diagnosis,
    probe_game_recording)
from montage_studio.planner import PlanError
from montage_studio.sequence_capture import (
    ThrottledCameraProxy, camera_send_decision, camera_send_hz)


class FakeApi:
    def __init__(self):
        self.renders = []
        self.playbacks = []

    def set_render(self, **kw):
        self.renders.append(kw)
        return {"ok": True}

    def set_playback(self, **kw):
        self.playbacks.append(kw)
        return {"ok": True}


def pose(x, rot=0.0):
    return {"selectionOffset": {"x": x, "y": 800.0, "z": 0.0},
            "cameraRotation": {"x": rot, "y": 0.0, "z": 0.0},
            "fieldOfView": 57.5}


class SendThrottleTests(unittest.TestCase):
    def test_hz_config_clamps_15_30_and_off(self):
        self.assertEqual(camera_send_hz({}), 20.0)
        self.assertEqual(
            camera_send_hz({"MONTAGE_CAMERA_SEND_HZ": "15"}), 15.0)
        self.assertEqual(
            camera_send_hz({"MONTAGE_CAMERA_SEND_HZ": "60"}), 30.0)
        self.assertEqual(
            camera_send_hz({"MONTAGE_CAMERA_SEND_HZ": "5"}), 15.0)
        self.assertIsNone(
            camera_send_hz({"MONTAGE_CAMERA_SEND_HZ": "0"}))
        self.assertEqual(
            camera_send_hz({"MONTAGE_CAMERA_SEND_HZ": "junk"}), 20.0)

    def test_decision_pure(self):
        last = ((0.0, 800.0, 0.0), (0.0, 0.0, 0.0), 57.5)
        moved = ((100.0, 800.0, 0.0), (0.0, 0.0, 0.0), 57.5)
        micro = ((1.0, 800.0, 0.0), (0.01, 0.0, 0.0), 57.5)
        self.assertEqual(camera_send_decision(
            None, None, 0.0, moved, 20.0), (True, "first"))
        self.assertEqual(camera_send_decision(
            0.0, last, 0.01, moved, 20.0), (False, "throttled"))
        self.assertEqual(camera_send_decision(
            0.0, last, 1.0, micro, 20.0), (False, "micro_change"))
        self.assertEqual(camera_send_decision(
            0.0, last, 0.05, moved, 20.0), (True, "send"))
        self.assertEqual(camera_send_decision(
            0.0, last, 0.01, moved, None), (True, "disabled"))

    def test_proxy_throttles_60hz_writes_to_20hz(self):
        api = FakeApi()
        now = [0.0]
        proxy = ThrottledCameraProxy(
            api, hz=20.0, clock=lambda: now[0])
        # Baseline (not playing) passes untouched.
        proxy.set_render(**pose(0.0))
        self.assertEqual(len(api.renders), 1)
        proxy.set_playback(paused=False)
        for i in range(1, 61):  # 1s of 60Hz director writes
            now[0] = i / 60.0
            proxy.set_render(**pose(i * 10.0))
        sent = proxy.diagnostics["sent_pose_writes"]
        # baseline + ~20Hz for 1s, far below 61 raw writes
        self.assertLessEqual(sent, 23)
        self.assertGreater(proxy.skipped_throttled, 30)
        # Pause flushes the pending final pose.
        before = len(api.renders)
        proxy.set_playback(paused=True)
        self.assertEqual(len(api.renders), before + 1)
        self.assertEqual(
            api.renders[-1]["selectionOffset"]["x"], 600.0)

    def test_proxy_micro_skip_and_structural_passthrough(self):
        api = FakeApi()
        now = [0.0]
        proxy = ThrottledCameraProxy(
            api, hz=20.0, clock=lambda: now[0])
        proxy.set_playback(paused=False)
        proxy.set_render(**pose(0.0))
        now[0] = 1.0
        proxy.set_render(**pose(1.0))  # micro: skipped
        self.assertEqual(len(api.renders), 1)
        self.assertEqual(proxy.skipped_micro, 1)
        # Structural keys are never throttled: send a pose,
        # then a structural+pose call inside the interval.
        proxy.set_render(**pose(500.0))
        now[0] = 1.01
        proxy.set_render(selectionName="Ahri", cameraMode="fps",
                         **pose(900.0))
        self.assertEqual(api.renders[-1]["selectionName"], "Ahri")
        self.assertNotIn("selectionOffset", api.renders[-1])

    def test_proxy_disabled_sends_everything(self):
        api = FakeApi()
        proxy = ThrottledCameraProxy(api, hz=None)
        proxy.set_playback(paused=False)
        for i in range(5):
            proxy.set_render(**pose(i * 10.0))
        self.assertEqual(len(api.renders), 5)


class SmoothingTests(unittest.TestCase):
    def test_spring_preserves_constant_and_ramp_no_lag(self):
        times = [i * 0.1 for i in range(41)]
        self.assertTrue(all(
            abs(v - 100.0) < 1e-9
            for v in spring_smooth(times, [100.0] * 41)))
        ramp = [i * 10.0 for i in range(41)]
        out = spring_smooth(times, ramp)
        # Zero phase: interior tracks the ramp, no trailing lag.
        self.assertAlmostEqual(out[20], ramp[20], delta=0.1)

    def test_spring_attenuates_spike_without_overshoot(self):
        times = [i / 60.0 for i in range(121)]
        vals = [0.0] * 60 + [300.0] + [0.0] * 60
        out = spring_smooth(times, vals)
        self.assertLess(max(out), 60.0)
        self.assertGreater(min(out), -5.0)

    def test_limit_kinematics_caps_all_three(self):
        times = [i * 0.1 for i in range(41)]
        vals = [0.0] * 20 + [500.0] + [0.0] * 20
        out = limit_kinematics(times, vals, 900.0, 4500.0, 45000.0)
        stats = kinematic_stats(times, out)
        self.assertLessEqual(stats["velocity_max"], 900.0 * 1.01)
        self.assertLessEqual(stats["accel_max"], 4500.0 * 1.01)
        self.assertLessEqual(stats["jerk_max"], 45000.0 * 1.01)
        # Already-smooth input is unchanged.
        smooth = [i * 1.0 for i in range(41)]
        self.assertEqual(
            limit_kinematics(times, smooth, 900.0, 4500.0, 45000.0),
            smooth)

    def test_smooth_target_path_reversal_reduced(self):
        times = [i / 60.0 for i in range(181)]
        # Zigzag target (direction reversal every frame).
        pts = [(100.0 if i % 2 else -100.0, 0.0, 0.0)
               for i in range(181)]
        out = smooth_target_path(times, pts)
        stats = kinematic_stats(times, [p[0] for p in out])
        self.assertLess(stats["velocity_max"], 900.0)
        # Interior: reversal oscillation is gone.
        self.assertLess(
            max(abs(p[0]) for p in out[30:-30]), 20.0)

    def test_solve_camera_reports_kinematic_limits(self):
        n = 61
        times = [i * 0.1 for i in range(n)]
        targets = [(i * 30.0, 0.0, 0.0) for i in range(n)]
        offsets = [(0.0, 900.0, -1100.0)] * n
        _off, _rot, rows, diag = solve_camera(
            times, targets, targets, offsets, [57.5] * n,
            kill_times=[3.0])
        self.assertIn("kinematic_limits", diag)
        self.assertIn("spring", diag["focus_smoothing"])
        yaw = diag["kinematic_observed"]["yaw"]
        self.assertLessEqual(
            yaw["accel_max"],
            diag["kinematic_limits"]["yaw_accel_max"] * 1.05)
        self.assertEqual(len(rows), n)


def synthetic_qa(duplicate_ratio=0.0):
    return {
        "duplicate_qa": {
            "duplicate_ratio": duplicate_ratio,
            "duplicate_longest_run": 3,
            "effective_fps": round(60 * (1 - duplicate_ratio), 1)},
        "dark_qa": {"buried_dark": False},
        "flicker_qa": {"flicker": False},
        "glitch_qa": {"detected_count": 0},
        "qa_measure_seconds": 0.01,
    }


class DuplicateGateTests(unittest.TestCase):
    def test_verdict_tiers(self):
        self.assertEqual(TAKE_DUPLICATE_REJECT_RATIO, 0.20)
        self.assertEqual(
            duplicate_gate_verdict(0.10)["verdict"], "pass")
        self.assertEqual(
            duplicate_gate_verdict(0.56)["verdict"], "reject")
        self.assertEqual(
            duplicate_gate_verdict(0.56, final_fallback=True)
            ["verdict"],
            "final_fallback_accepted_with_warning")
        # Strict (game-side) keeps the 5% limit, no waiver.
        self.assertEqual(
            duplicate_gate_verdict(0.10, strict=True,
                                   final_fallback=True)["verdict"],
            "reject")
        self.assertEqual(
            duplicate_gate_verdict(None)["verdict"], "unmeasured")

    def run_qa(self, ratio, **kw):
        with mock.patch(
                "montage_studio.camera_diagnostics.measure_take_qa",
                return_value=synthetic_qa(ratio)):
            return live_capture._qa_and_repair_take(
                Path("take.mp4"), "ffmpeg", 0, 180, [90],
                lambda *_: None, "shot-001：", **kw)

    def test_sequence_tier_rejects_over_20pct(self):
        with self.assertRaises(PlanError):
            self.run_qa(0.56, duplicate_reject_ratio=0.20)
        # Under the limit passes the same tier.
        qa = self.run_qa(0.10, duplicate_reject_ratio=0.20)
        self.assertEqual(
            qa["strict_gate"]["duplicate_reject_ratio"], 0.20)

    def test_final_fallback_accepts_with_warning_and_verdict(self):
        qa = self.run_qa(0.56)  # no reject ratio: final fallback
        info = {"duplicate_qa": qa["duplicate_qa"],
                "dark_qa": qa["dark_qa"]}
        messages = []
        live_capture._accept_defect_warnings(
            info, "shot-001", messages.append, final_fallback=True)
        self.assertTrue(info["duplicate_qa"]["accepted_over_limit"])
        self.assertEqual(
            info["duplicate_qa"]["duplicate_gate"]["verdict"],
            "final_fallback_accepted_with_warning")
        self.assertTrue(any("20%の採用上限超え" in m
                            for m in messages))

    def test_report_carries_gate_verdict(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "output_start": 0, "output_end": 360}]}
        captures = {"shot-001": {"qa": {
            "frames": 360, "expected_frames": 360,
            "duplicate_qa": {"duplicate_ratio": 0.56,
                             "effective_fps": 26.4,
                             "final_fallback_accepted": True}}}}
        report = build_report(plan, captures)
        gate = report["shots"][0]["duplicate_gate"]
        self.assertEqual(
            gate["verdict"],
            "final_fallback_accepted_with_warning")
        self.assertEqual(gate["limit"], 0.20)


class DurationDiagnosisTests(unittest.TestCase):
    def test_522_timestamp_stretch(self):
        # Right frame count, 5.22x duration: timestamps stretched.
        diag = duration_ratio_diagnosis(
            6.0, 31.32, frames=360, expected_frames=360, fps=60)
        self.assertAlmostEqual(diag["duration_ratio"], 5.22, places=2)
        self.assertEqual(diag["requested_seconds"], 6.0)
        self.assertEqual(diag["measured_seconds"], 31.32)
        self.assertEqual(diag["classification"], "timestamp_stretch")
        self.assertAlmostEqual(diag["implied_fps"], 11.49, places=1)
        codes = [c["code"] for c in diag["cause_candidates"]]
        self.assertEqual(codes[0], "render_rate_timestamps")
        # 5.22 matches no fixed unit factor: low likelihood.
        fixed = [c for c in diag["cause_candidates"]
                 if c["code"] == "fixed_unit_factor"][0]
        self.assertEqual(fixed["likelihood"], "low")
        self.assertTrue(diag["next_checks_ja"])

    def test_522_extra_frames(self):
        diag = duration_ratio_diagnosis(
            6.0, 31.32, frames=1879, expected_frames=360, fps=60)
        self.assertEqual(diag["classification"], "extra_frames")
        self.assertEqual(diag["cause_candidates"][0]["code"],
                         "window_longer_than_requested")

    def test_ok_and_fixed_factor(self):
        self.assertEqual(duration_ratio_diagnosis(
            6.0, 6.05, frames=363)["classification"], "ok")
        diag = duration_ratio_diagnosis(
            6.0, 12.0, frames=360, expected_frames=360)
        fixed = [c for c in diag["cause_candidates"]
                 if c["code"] == "fixed_unit_factor"][0]
        self.assertEqual(fixed["likelihood"], "high")

    def test_probe_evidence_carries_diagnosis(self):
        import json as _json

        class Proc:
            returncode = 0
            stderr = ""
            stdout = _json.dumps({
                "streams": [{
                    "codec_name": "vp9", "width": 1920,
                    "height": 1080, "avg_frame_rate": "60/1",
                    "r_frame_rate": "60/1",
                    "time_base": "1/1000",
                    "nb_frames": "360",
                    "nb_read_frames": "360"}],
                "format": {"duration": "31.32"}})

        with self.assertRaises(GameRecordingProbeError) as ctx:
            probe_game_recording(
                "take.webm", "ffprobe", expected_seconds=6.0,
                runner=lambda *a, **kw: Proc())
        diag = ctx.exception.evidence["duration_ratio_diagnosis"]
        self.assertEqual(diag["classification"], "timestamp_stretch")
        self.assertAlmostEqual(diag["duration_ratio"], 5.22, places=2)
        self.assertEqual(
            ctx.exception.evidence["stream_time_base"], "1/1000")


if __name__ == "__main__":
    unittest.main()


class LeagueDirectorOfficialTests(unittest.TestCase):
    """fix66: official LeagueDirector recording procedure."""

    def test_request_body_official_exact(self):
        from montage_studio.game_recording import (
            build_recording_request)
        # fix69: width/height sent only when explicit
        # (720p variant D); default is official parity.
        request = build_recording_request(
            "out.webm", 100.0, 106.0, replay_speed=1.0)
        self.assertEqual(set(request), {
            "recording", "codec", "startTime", "endTime",
            "framesPerSecond", "enforceFrameRate",
            "lossless", "path"})
        self.assertNotIn("width", request)
        self.assertNotIn("height", request)
        self.assertNotIn("replaySpeed", request)
        self.assertTrue(request["recording"])
        self.assertFalse(request["enforceFrameRate"])  # fix67

    def test_play_before_recording_post_and_method_recorded(self):
        from montage_studio.game_recording import (
            RECORDING_METHOD, GameRecordingSession)
        calls = []

        class Api:
            def get(self, path):
                return {"recording": False}

            def set_playback(self, **kw):
                calls.append(("play", kw))

            def post(self, path, body):
                calls.append(("post", path, dict(body)))
                return {}

        session = GameRecordingSession(
            Api(), env={"MONTAGE_GAME_RECORDING": "1"})
        self.assertTrue(session.start("out.webm", 100.0, 106.0))
        # playback.play() (paused=False only, no seek/speed)
        # immediately before the recording POST.
        self.assertEqual(calls[0], ("play", {"paused": False}))
        self.assertEqual(calls[1][0], "post")
        self.assertEqual(calls[1][1], "/replay/recording")
        self.assertNotIn("replaySpeed", calls[1][2])
        diag = session.diagnostics
        self.assertEqual(diag["recording_method"],
                         RECORDING_METHOD)
        self.assertTrue(diag["playback_play_before_recording"])

    def test_plan_and_probe_record_method(self):
        from montage_studio.game_recording import (
            RECORDING_METHOD, plan_game_recording_takes)
        plan = plan_game_recording_takes(
            [("shot-001", 100.0, 106.0)], "/tmp/x")
        self.assertEqual(plan["recording_method"],
                         RECORDING_METHOD)
        self.assertNotIn(
            "replaySpeed", plan["takes"][0]["request"])


class P0ExperimentTests(unittest.TestCase):
    def test_experiment_defaults_official_baseline(self):
        from montage_studio.game_recording import (
            recording_experiment)
        base = recording_experiment({})
        self.assertEqual(base["label"], "official_baseline")
        self.assertEqual(base["fps"], 60.0)
        self.assertFalse(base["enforce_frame_rate"])  # fix67
        self.assertIsNone(base["send_replay_speed"])
        self.assertTrue(base["play_before_recording"])

    def test_experiment_one_variable_labels(self):
        from montage_studio.game_recording import (
            recording_experiment)
        self.assertEqual(recording_experiment(
            {"MONTAGE_RECORDING_FPS": "144"})["label"],
            "experiment:fps=144")
        self.assertEqual(recording_experiment(
            {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE": "1"})
            ["label"], "experiment:enforceFrameRate=true")
        self.assertEqual(recording_experiment(
            {"MONTAGE_RECORDING_SEND_REPLAY_SPEED": "1.0"})
            ["label"], "experiment:+replaySpeed=1")
        self.assertEqual(recording_experiment(
            {"MONTAGE_RECORDING_NO_PLAY": "1"})["label"],
            "experiment:-play")
        # Invalid values fall back to baseline.
        self.assertEqual(recording_experiment(
            {"MONTAGE_RECORDING_FPS": "junk"})["label"],
            "official_baseline")

    def test_session_experiment_applies_and_logs(self):
        from montage_studio.game_recording import (
            GameRecordingSession)
        calls = []

        class Api:
            def get(self, path):
                return {"recording": False}

            def set_playback(self, **kw):
                calls.append(("play", kw))

            def post(self, path, body):
                calls.append(("post", dict(body)))
                return {}

        session = GameRecordingSession(Api(), env={
            "MONTAGE_GAME_RECORDING": "1",
            "MONTAGE_RECORDING_FPS": "144"})
        self.assertTrue(session.start("out.webm", 100.0, 106.0))
        body = calls[-1][1]
        self.assertEqual(body["framesPerSecond"], 144.0)
        self.assertNotIn("replaySpeed", body)
        self.assertEqual(
            session.diagnostics["recording_experiment"]["label"],
            "experiment:fps=144")
        # -play experiment skips play() and says so.
        calls.clear()
        session2 = GameRecordingSession(Api(), env={
            "MONTAGE_GAME_RECORDING": "1",
            "MONTAGE_RECORDING_NO_PLAY": "1"})
        self.assertTrue(session2.start("out.webm", 100.0, 106.0))
        self.assertEqual([c[0] for c in calls], ["post"])
        self.assertFalse(session2.diagnostics[
            "playback_play_before_recording"])

    def test_playback_slope_and_frame_intervals(self):
        from montage_studio.game_recording import (
            frame_interval_stats, playback_slope)
        slow = playback_slope([(0.0, 100.0), (10.0, 102.0)])
        self.assertEqual(slow["slope"], 0.2)
        self.assertIsNone(playback_slope([(0.0, 100.0)])["slope"])
        stats = frame_interval_stats(
            [i / 60.0 for i in range(61)] + [1.0])
        self.assertEqual(stats["interval_ms_median"], 16.667)
        self.assertGreaterEqual(stats["near_zero_intervals"], 1)

    def test_p0_summary_in_report(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "output_start": 0, "output_end": 360}]}
        captures = {"shot-001": {"qa": {
            "frames": 360, "expected_frames": 360,
            "duplicate_qa": {"duplicate_ratio": 0.1,
                             "effective_fps": 54.0},
            "game_recording": {
                "recording_method": "leaguedirector_official_v2_enforce_false",
                "recording_experiment": {
                    "label": "official_baseline"},
                "playback_slope": {"slope": 0.2, "samples": 5},
                "probe": {"frame_intervals": {
                    "interval_ms_median": 83.3}}}}}}
        p0 = build_report(plan, captures)["shots"][0][
            "p0_experiment"]
        self.assertEqual(p0["playback_slope"]["slope"], 0.2)
        self.assertEqual(
            p0["frame_intervals"]["interval_ms_median"], 83.3)
        self.assertEqual(p0["duplicate_ratio"], 0.1)
        self.assertEqual(
            p0["recording_experiment"]["label"],
            "official_baseline")


class AutoDiagnosticTests(unittest.TestCase):
    def test_run_recording_diagnostics_all_conditions(self):
        import json as _json
        import tempfile
        from pathlib import Path as _Path
        from montage_studio.game_recording import (
            run_recording_diagnostics)
        calls = []

        class Api:
            def __init__(self):
                self.recording = False
                self.gets_since_start = 0
                self.time = 100.0

            def seek(self, t):
                calls.append(("seek", t))
                self.time = t

            def set_playback(self, **kw):
                calls.append(("play", kw))

            def playback(self):
                self.time += 0.25
                return {"time": self.time, "paused": False}

            def get(self, path):
                if self.recording:
                    self.gets_since_start += 1
                    if self.gets_since_start >= 2:
                        self.recording = False
                return {"recording": self.recording}

            def post(self, path, body):
                calls.append(("post", path, dict(body)))
                if body.get("recording"):
                    self.recording = True
                    self.gets_since_start = 0
                    _Path(body["path"]).write_bytes(b"x" * 100)
                return {}

        with tempfile.TemporaryDirectory() as tmp:
            messages = []
            report = run_recording_diagnostics(
                Api(), tmp, 100.0, 120.0,  # clamped to 6s
                progress=messages.append, env={})
            self.assertEqual(report["window"]["seconds"], 6.0)
            names = [c["name"] for c in report["conditions"]]
            # fix69: external main + variants A-D,F
            self.assertEqual(names, [
                "variant_main_external_capture_framecap",
                "variant_a_no_fps_lossless_off",
                "variant_b_fps60_lossless_off",
                "variant_c_fps30_lossless_off",
                "variant_d_720p_no_fps_lossless_off",
                "variant_f_framecap60_lossless_off"])
            # fix67: probe evidence always attempted, so a
            # fake clip lands in probe_failed with fields set.
            self.assertTrue(all(
                c["status"] in ("recorded", "probe_failed",
                                "probe_passed", "failed")
                and "nb_frames" in c and "duration" in c
                for c in report["conditions"]))
            requests = [c[2] for c in calls
                        if c[0] == "post" and c[2].get("recording")]
            # Main is external capture (no recording POST);
            # F fails before POST when game.cfg is absent
            # (VM), so A-D post.
            self.assertEqual(len(requests), 4)
            # A: no framesPerSecond, lossless off
            self.assertNotIn("framesPerSecond", requests[0])
            self.assertFalse(requests[0]["lossless"])
            self.assertFalse(requests[0]["enforceFrameRate"])
            # B: fps60, lossless off
            self.assertEqual(requests[1]["framesPerSecond"], 60.0)
            self.assertFalse(requests[1]["lossless"])
            # C: fps30, lossless off (Gemini fixed off)
            self.assertEqual(requests[2]["framesPerSecond"], 30.0)
            self.assertFalse(requests[2]["lossless"])
            # D: 720p sent explicitly
            self.assertEqual(
                (requests[3]["width"], requests[3]["height"]),
                (1280, 720))
            self.assertTrue(all(
                "replaySpeed" not in r for r in requests))
            # h264 preferred on every variant
            self.assertTrue(all(
                r["codec"] == "h264" for r in requests))
            # play() before every recording POST.
            plays = [c for c in calls if c[0] == "play"]
            self.assertGreaterEqual(len(plays), 4)  # A-D + main
            saved = _json.loads(_Path(
                report["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(
                saved["recording_method"],
                "leaguedirector_official_v6_external_main")
            self.assertEqual(len(saved["conditions"]), 6)
