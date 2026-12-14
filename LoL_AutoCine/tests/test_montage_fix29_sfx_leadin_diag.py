"""fix29: no kill SFX, standard lead-in, camera diagnostics JSON.

Aimin 2026-12-12: synthesized kill sounds are out for good; the
lead-in before a kill is the fix63 standard 1.5 seconds; and every production
writes a camera diagnostics JSON so jerkiness has measured causes.
Synthetic data only.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import camera_diagnostics, presentation
from montage_studio.planner import Preferences, importance_lengths
from montage_studio.production_render import _music_presentation


def _plan_with_audio(sfx_volume):
    return {
        "shots": [{"shot_id": "shot-001", "output_start": 0,
                   "output_end": 360}],
        "auto_judgment": {"shots": [{"presentation": {
            "energy": 0.8,
            "audio_events": [{"time": 4.0, "stop": True,
                              "depth": 0.9,
                              "sfx_volume": sfx_volume}]}}]},
    }


class NoKillSfxTests(unittest.TestCase):
    def test_presentation_generates_no_sfx_volume(self):
        shot = {"output_start": 0, "output_end": 360,
                "events": [{"role": "kill", "output_frame": 240}]}
        row = {"tier": "hot", "energy": 0.9, "is_final": True}
        pres = presentation.build_presentation(shot, row)
        for event in pres.get("audio_events") or []:
            self.assertEqual(event["sfx_volume"], 0.0)
            self.assertGreater(event["depth"], 0)  # ducking stays

    def test_old_plan_sfx_volume_is_never_mixed(self):
        expr, sfx = _music_presentation(_plan_with_audio(0.8))
        self.assertIsNotNone(expr)      # ducking expression remains
        self.assertEqual(sfx, [])       # but no SFX events, ever

    def test_validation_forces_sfx_volume_zero(self):
        pres = {"audio_events": [{"time": 1.0, "stop": True,
                                  "depth": 0.5, "sfx_volume": 0.8}]}
        cleaned = presentation.validate_presentation(pres)
        self.assertEqual(
            cleaned["audio_events"][0]["sfx_volume"], 0.0)


class LeadInTests(unittest.TestCase):
    def test_default_lead_in_is_standard_fix63(self):
        self.assertEqual(Preferences().pre, 1.5)  # fix63 standard
        self.assertEqual(Preferences().post, 1.2)

    def test_importance_lead_ins_standard_fix63(self):
        prefs = Preferences()
        single, _ = importance_lengths(["kill"], prefs)
        multi, _ = importance_lengths(["kill", "kill"], prefs)
        assist, _ = importance_lengths(["assist"], prefs)
        self.assertAlmostEqual(single, 1.5)
        self.assertAlmostEqual(multi, 1.725)   # double x1.15
        self.assertAlmostEqual(assist, 1.2)    # assist x0.8
        for pre in (single, multi, assist):
            self.assertGreaterEqual(pre, 1.0)
            self.assertLessEqual(pre, 2.0)


def _captures(samples):
    return {"shot-001": {"qa": {
        "frames": 330, "expected_frames": 336, "fps": 60.0,
        "take_duration_seconds": 5.6,
        "duration_overhead_seconds": 0.0,
        "event_offset_seconds": [0.02],
        "event_sync_correction_seconds": 0.02,
        "event_sync_residual_max_seconds": 0.01,
        "camera_diagnostics": {"samples": samples, "errors": 0,
                               "api_slow_calls": 3,
                               "max_clock_drift": 0.01}}}}


PLAN = {"shots": [
    {"shot_id": "shot-001", "output_start": 0, "output_end": 336,
     "camera": {"style": "lolnam_cinema"}},
    {"shot_id": "shot-002", "output_start": 336, "output_end": 600,
     "camera": {"style": "third"}}]}


class CameraDiagnosticsTests(unittest.TestCase):
    def test_jerky_samples_get_japanese_causes(self):
        samples = [
            {"interval_ms": ms, "latency_ms": lat,
             "offset_delta": off, "yaw_delta_degrees": yaw,
             "angular_speed_deg_per_sec": ang, "speed": 1.0}
            for ms, lat, off, yaw, ang in [
                (16.7, 10, 5, 0.04, 2.4), (16.7, 12, 6, 0.04, 2.4),
                (80.0, 90, 200, 0.8, 10.0), (16.7, 11, 5, 0.04, 2.4),
                (70.0, 85, 180, 0.7, 9.0), (16.7, 10, 5, 0.04, 2.4)]]
        report = camera_diagnostics.build_report(
            PLAN, _captures(samples))
        self.assertEqual(report["filmed_shots"], 1)
        shot = report["shots"][0]
        self.assertEqual(shot["director"]["api_sends"], 6)
        self.assertIsNotNone(
            shot["director"]["send_interval_ms"]["stdev"])
        causes = "\n".join(shot["suspected_causes_ja"])
        self.assertIn("ばらつき", causes)
        self.assertIn("角速度", causes)
        # Unfilmed shot is labelled, not diagnosed.
        self.assertFalse(report["shots"][1]["filmed_3d"])

    def test_smooth_samples_report_no_major_abnormality(self):
        samples = [{"interval_ms": 16.7, "latency_ms": 12,
                    "offset_delta": 5, "yaw_delta_degrees": 0.04,
                    "angular_speed_deg_per_sec": 2.4, "speed": 1.0}
                   for _ in range(30)]
        captures = _captures(samples)
        captures["shot-001"]["qa"]["frames"] = 336
        report = camera_diagnostics.build_report(PLAN, captures)
        causes = "\n".join(
            report["shots"][0]["suspected_causes_ja"])
        self.assertIn("大きな異常はありません", causes)

    def test_write_report_creates_json_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.camera-diagnostics.json"
            camera_diagnostics.write_report(path, PLAN, _captures([]))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                data["schema"],
                "AC_MONTAGE_CAMERA_DIAGNOSTICS_V1")
            self.assertIn("説明", data)

    def test_director_records_samples(self):
        from core.camera import CameraDirector

        class Api:
            def playback(self):
                return {"time": 0.0}
            def set_render(self, **body):
                pass
            def set_playback(self, **body):
                pass

        director = CameraDirector(Api(), plan=None)
        director._last_render_body = {
            "selectionOffset": {"x": 0, "y": 100, "z": 0},
            "cameraRotation": {"x": 10.0}}
        director._record_diag(
            {"selectionOffset": {"x": 30, "y": 100, "z": 40},
             "cameraRotation": {"x": 10.05}},
            interval=1 / 60, api_ms=12.0, speed=1.0)
        diag = director.diagnostics()
        self.assertEqual(len(diag["samples"]), 1)
        sample = diag["samples"][0]
        self.assertAlmostEqual(sample["offset_delta"], 50.0)
        self.assertAlmostEqual(sample["angular_speed_deg_per_sec"],
                               3.0, places=3)


if __name__ == "__main__":
    unittest.main()
