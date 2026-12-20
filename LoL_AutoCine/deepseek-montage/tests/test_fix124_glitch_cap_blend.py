"""fix124: repair cap 400 (all candidates), 1-shot blend /
phase / static-camera experiments, 20Hz diff metric.

montage_19 evidence: 311 candidates (strong36 + promoted139
+ weak136), cap=100 dropped 75 promoted and left 211
unrepaired; 38 strong isolated frames reached the final
video.  Repair measured ~0.45s/frame (100 in 44.91s), so
311 candidates ~= 140s inside the 150s target.  blend was
already sent as "linear"; the smoothstep spelling is
unverified, so it stays env-gated (MONTAGE_BLEND, 1 shot)
with the POST response logged.  Phase experiment is ONE of
8.3ms / 25ms via the existing MONTAGE_RECORD_OFFSET_MS.
Static-camera diagnostic is MONTAGE_STATIC_CAMERA=1, 1 shot.
Blend/static default off; the measured 8.3ms phase offset
became the default (shot-004: 87 -> 0 candidates, 20Hz
ratio 0.745 -> 0.041, reproduced; shot-001: 2 -> 0,
0.540 -> 0.066).  smoothStep was valid but ineffective
(87 -> 87, ratio 0.787); SmoothStep was rejected (400).
Static camera gave 0 candidates (key/motion side).
"""
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc
from montage_studio import replay_film as rf


def _src(mod):
    return pathlib.Path(mod.__file__).read_text(encoding="utf-8")


def _frames_with(events, n=40, base=100):
    frames = [bytes([base]) * 100 for _ in range(n)]
    for idx, val in events.items():
        frames[idx] = bytes([val]) * 100
    return frames


def _shot(shot_id="shot-001"):
    return {"shot_id": shot_id, "start": 100.0, "end": 105.0,
            "camera": {"scene_keyframes": [
                {"t": i * 0.05, "yaw": i * 0.2, "pitch": 35.0,
                 "dist": 1100.0} for i in range(101)]}}


class _EnvGuard(unittest.TestCase):
    KEYS = ("MONTAGE_BLEND", "MONTAGE_BLEND_SHOT",
            "MONTAGE_STATIC_CAMERA",
            "MONTAGE_STATIC_CAMERA_SHOT",
            "MONTAGE_RECORD_OFFSET_MS",
            "MONTAGE_RECORD_OFFSET_SHOT")

    def setUp(self):
        self._env = dict(os.environ)
        for k in self.KEYS:
            os.environ.pop(k, None)
        rf._blend_used = False
        rf._static_camera_used = False
        rf._record_offset_used = False

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        rf._blend_used = False
        rf._static_camera_used = False
        rf._record_offset_used = False


class TestRepairCap400(unittest.TestCase):
    def test_effective_cap_and_legacy_kept(self):
        # fix123 constant kept (existing tests/audit);
        # effective default cap is 400.
        self.assertEqual(oc.GLITCH_REPAIR_CAP, 100)
        self.assertEqual(oc.GLITCH_REPAIR_CAP_EFFECTIVE, 400)
        self.assertEqual(oc.GLITCH_REPAIR_TIME_TARGET_S, 150.0)
        # montage_19 arithmetic: 311 candidates fit the cap
        # and the 150s target at the measured 0.45s/frame.
        self.assertLessEqual(311, oc.GLITCH_REPAIR_CAP_EFFECTIVE)
        self.assertLessEqual(
            311 * oc.GLITCH_REPAIR_SECONDS_PER_FRAME, 150.0)

    def test_weak_fills_after_promoted(self):
        # strong at 2, promoted at 5, weak (loose span) at 8:
        # neighbours 100/108 around 76 -> dmin=24, span=8.
        frames = _frames_with({2: 10, 5: 80}, n=14)
        frames[8] = bytes([76]) * 100
        frames[9] = bytes([108]) * 100
        frames[10] = bytes([108]) * 100
        cls = oc.classify_isolated_frames(frames)
        self.assertEqual(cls["strong"], [2])
        self.assertEqual(cls["promoted"], [5])
        self.assertIn(8, cls["weak"])
        # default cap: everything repaired, nothing dropped
        selected, dropped = oc.select_glitch_repair([cls])
        self.assertEqual(selected[0], [2, 5, 8])
        self.assertEqual(dropped, 0)
        # explicit small cap: strong > promoted > weak
        selected, dropped = oc.select_glitch_repair([cls],
                                                    cap=2)
        self.assertEqual(selected[0], [2, 5])
        self.assertEqual(dropped, 1)  # weak cut first
        selected, dropped = oc.select_glitch_repair([cls],
                                                    cap=1)
        self.assertEqual(selected[0], [2])  # strong survives
        self.assertEqual(dropped, 2)

    def test_all_311_style_candidates_selected(self):
        # 4 sources x ~80 promoted candidates each = 320,
        # all under the 400 cap, none dropped.
        classes = []
        for _ in range(4):
            events = {i: 80 for i in range(4, 4 + 80 * 9, 9)}
            classes.append(oc.classify_isolated_frames(
                _frames_with(events, n=4 + 80 * 9 + 4)))
        total = sum(len(c["candidates"]) for c in classes)
        self.assertEqual(total, 320)
        selected, dropped = oc.select_glitch_repair(classes)
        self.assertEqual(sum(len(s) for s in selected), 320)
        self.assertEqual(dropped, 0)

    def test_cap_wired_in_render_log(self):
        src = _src(oc)
        self.assertIn("GLITCH_REPAIR_CAP_EFFECTIVE", src)
        self.assertIn('"repair_cap": GLITCH_REPAIR_CAP_EFFECTIVE',
                      src)
        self.assertIn("diff_20hz_ratio", src)


class TestDiff20Hz(unittest.TestCase):
    def test_period3_pulsation_detected(self):
        # diff series with period 3 (20Hz at 60fps): frame
        # values step so consecutive diffs repeat every 3.
        frames = []
        val = 100
        steps = [30, 0, 0]
        for i in range(61):
            frames.append(bytes([val]) * 100)
            val = 100 if val != 100 else 130
            if i % 3 == 2:
                val = 100
        cls = oc.classify_isolated_frames(frames)
        self.assertGreater(cls["diff_mean"], 0)
        self.assertGreater(cls["diff_20hz_ratio"], 0.5)

    def test_constant_motion_low_20hz(self):
        # steady ramp: constant diff -> no 20Hz component
        frames = [bytes([50 + i]) * 100 for i in range(40)]
        cls = oc.classify_isolated_frames(frames)
        self.assertAlmostEqual(cls["diff_mean"], 1.0, places=3)
        self.assertLess(cls["diff_20hz_ratio"], 0.05)

    def test_empty_frames(self):
        cls = oc.classify_isolated_frames([])
        self.assertEqual(cls["diff_20hz_ratio"], 0.0)
        self.assertEqual(cls["candidates"], [])


class TestBlendExperiment(_EnvGuard):
    def test_default_linear_everywhere(self):
        seq = rf.build_sequence(_shot(), (1000.0, 0.0, 2000.0))
        for track in ("cameraPosition", "cameraRotation",
                      "fieldOfView"):
            self.assertTrue(all(k["blend"] == "linear"
                                for k in seq[track]))

    def test_env_blend_one_shot_only(self):
        os.environ["MONTAGE_BLEND"] = "smoothStep"
        logs = []
        seq = rf.build_sequence(_shot("shot-001"),
                                (1000.0, 0.0, 2000.0),
                                progress=logs.append)
        self.assertTrue(all(k["blend"] == "smoothStep"
                            for k in seq["cameraPosition"]))
        self.assertTrue(all(k["blend"] == "smoothStep"
                            for k in seq["cameraRotation"]))
        # playbackSpeed is not the variable: stays linear
        self.assertTrue(all(k["blend"] == "linear"
                            for k in seq["playbackSpeed"]))
        self.assertTrue(any("[BLEND-EXPERIMENT]" in m
                            and "smoothStep" in m for m in logs))
        # second shot in the same process stays linear
        seq2 = rf.build_sequence(_shot("shot-002"),
                                 (1000.0, 0.0, 2000.0))
        self.assertTrue(all(k["blend"] == "linear"
                            for k in seq2["cameraPosition"]))

    def test_spelling_preserved_exactly(self):
        for spelling in ("smoothStep", "SmoothStep"):
            rf._blend_used = False
            os.environ["MONTAGE_BLEND"] = spelling
            self.assertEqual(
                rf._blend_for_shot({"shot_id": "s"}), spelling)

    def test_shot_selector_and_invalid(self):
        os.environ["MONTAGE_BLEND"] = "smoothStep"
        os.environ["MONTAGE_BLEND_SHOT"] = "shot-003"
        self.assertEqual(
            rf._blend_for_shot({"shot_id": "shot-001"}),
            "linear")
        self.assertEqual(
            rf._blend_for_shot({"shot_id": "shot-003"}),
            "smoothStep")
        rf._blend_used = False
        os.environ.pop("MONTAGE_BLEND_SHOT")
        os.environ["MONTAGE_BLEND"] = "smooth step!"
        logs = []
        self.assertEqual(
            rf._blend_for_shot({"shot_id": "s"}, logs.append),
            "linear")
        self.assertTrue(any("invalid" in m for m in logs))


class TestPostSequenceLogging(_EnvGuard):
    def test_response_logged_and_reject_retries_linear(self):
        calls = []

        def fake_raw(method, path, payload=None, timeout=3.0):
            calls.append(payload)
            blends = {k["blend"]
                      for k in payload["cameraPosition"]}
            if blends == {"smoothStep"}:
                return 400, '{"error":"bad blend"}'
            return 200, '{"ok":true}'

        orig = rf._http_raw
        rf._http_raw = fake_raw
        try:
            os.environ["MONTAGE_BLEND"] = "smoothStep"
            seq = rf.build_sequence(_shot(),
                                    (1000.0, 0.0, 2000.0))
            logs = []
            status, body, used = rf._post_sequence(
                seq, _shot(), logs.append)
        finally:
            rf._http_raw = orig
        self.assertEqual(status, 200)
        self.assertEqual(used, "linear")  # fell back
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("post_status=400" in m
                            and "bad blend" in m for m in logs))
        self.assertTrue(any("linear retry" in m for m in logs))

    def test_accepted_blend_no_retry(self):
        def fake_raw(method, path, payload=None, timeout=3.0):
            return 200, ""

        orig = rf._http_raw
        rf._http_raw = fake_raw
        try:
            os.environ["MONTAGE_BLEND"] = "SmoothStep"
            seq = rf.build_sequence(_shot(),
                                    (1000.0, 0.0, 2000.0))
            logs = []
            status, body, used = rf._post_sequence(
                seq, _shot(), logs.append)
        finally:
            rf._http_raw = orig
        self.assertEqual((status, used), (200, "SmoothStep"))
        self.assertTrue(any("blend=SmoothStep" in m
                            and "post_status=200" in m
                            for m in logs))


class TestPhaseExperiment(_EnvGuard):
    def test_half_frame_8_3ms(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "8.3"
        self.assertAlmostEqual(
            rf._record_offset_s({"shot_id": "shot-001"}),
            0.0083, places=6)
        # one shot only
        self.assertEqual(
            rf._record_offset_s({"shot_id": "shot-002"}), 0.0)

    def test_25ms_still_works(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "25"
        self.assertEqual(
            rf._record_offset_s({"shot_id": "s"}), 0.025)

    def test_default_8_3ms_every_shot(self):
        # env unset: fix124 measured default on every shot
        self.assertEqual(rf.DEFAULT_RECORD_OFFSET_S, 0.0083)
        for sid in ("shot-001", "shot-002"):
            offset, source = rf._effective_record_offset_s(
                {"shot_id": sid})
            self.assertEqual(offset, 0.0083)
            self.assertEqual(source, "default_fix124")

    def test_env_restores_one_shot_experiment(self):
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "0"
        offset, source = rf._effective_record_offset_s(
            {"shot_id": "shot-001"})
        self.assertEqual(offset, 0.0)  # explicit A/B baseline
        self.assertEqual(source, "experiment_env")
        os.environ["MONTAGE_RECORD_OFFSET_MS"] = "25"
        offset, _ = rf._effective_record_offset_s(
            {"shot_id": "shot-001"})
        self.assertEqual(offset, 0.025)
        offset, _ = rf._effective_record_offset_s(
            {"shot_id": "shot-002"})
        self.assertEqual(offset, 0.0)  # 1-shot only


class TestStaticCamera(_EnvGuard):
    def test_default_off_camera_moves(self):
        seq = rf.build_sequence(_shot(), (1000.0, 0.0, 2000.0))
        poses = {(k["value"]["x"], k["value"]["z"])
                 for k in seq["cameraPosition"]}
        self.assertGreater(len(poses), 1)

    def test_static_one_shot(self):
        os.environ["MONTAGE_STATIC_CAMERA"] = "1"
        logs = []
        seq = rf.build_sequence(_shot("shot-001"),
                                (1000.0, 0.0, 2000.0),
                                progress=logs.append)
        for track in ("cameraPosition", "cameraRotation",
                      "fieldOfView"):
            values = [k["value"] for k in seq[track]]
            self.assertTrue(all(v == values[0] for v in values))
        # key times/blend untouched: only motion removed
        times = [k["time"] for k in seq["cameraPosition"]]
        self.assertEqual(times, sorted(times))
        self.assertGreater(len(times), 10)
        self.assertTrue(any("[STATIC-CAMERA]" in m
                            for m in logs))
        # second shot moves again
        seq2 = rf.build_sequence(_shot("shot-002"),
                                 (1000.0, 0.0, 2000.0))
        poses = {(k["value"]["x"], k["value"]["z"])
                 for k in seq2["cameraPosition"]}
        self.assertGreater(len(poses), 1)

    def test_static_selector(self):
        os.environ["MONTAGE_STATIC_CAMERA"] = "1"
        os.environ["MONTAGE_STATIC_CAMERA_SHOT"] = "shot-002"
        self.assertFalse(
            rf._static_camera_for_shot({"shot_id": "shot-001"}))
        self.assertTrue(
            rf._static_camera_for_shot({"shot_id": "shot-002"}))
        self.assertFalse(
            rf._static_camera_for_shot({"shot_id": "shot-002"}))


if __name__ == "__main__":
    unittest.main()
