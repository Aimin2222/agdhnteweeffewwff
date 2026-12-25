"""fix235: progress one-command answer + hard narrowing.

montage_58: worker recorded progress but no reader, so
"where is it?" went unanswered 44min; and each attempt
died on one new hard field (effect_enhance ->
push_in_curve -> occupancy).
"""
import json
import tempfile
import unittest
from pathlib import Path

from montage_studio import ai_director as ad
from montage_studio import progress_status as ps


class TestProgressStatus235(unittest.TestCase):
    def _write(self, d):
        snap = {
            "status": "running", "stage": "ai_master",
            "stage_index": 3, "completed": 2, "total": 9,
            "percent": 22.2, "percent_basis": "2/9 stages",
            "attempt": 3, "elapsed_s": 600.0,
            "stage_elapsed_s": 120.0,
            "waiting_for": "AI待ち shot-009 attempt=3",
            "sub_progress": {"current": 9, "total": 14,
                             "label": "9/14"},
            "last_message": "AI-MASTER shot-009/14",
            "last_log_at": "2026-12-25T20:54:00",
            "seconds_since_last_log": 30.0,
            "stalled": False, "error": "",
            "updated_at": "2026-12-25T20:54:30",
            "events": [
                {"kind": "fail", "message": "x"},
                {"kind": "fail", "message": "y"},
                {"kind": "retry", "message": "z"}],
            "log_file": str(Path(d) / "m.progress.log"),
        }
        (Path(d) / "m.progress.json").write_text(
            json.dumps(snap), encoding="utf-8")
        (Path(d) / "m.progress.log").write_text(
            "EVENT:fail AUTO_FAILED\n"
            "fix232 修正 applied\n", encoding="utf-8")
        return Path(d) / "m.mp4"

    def test_one_command_answer(self):
        with tempfile.TemporaryDirectory() as d:
            st = ps.read_status(self._write(d))
            self.assertEqual(st["stage"], "ai_master")
            self.assertEqual(
                (st["completed"], st["total"]), (2, 9))
            self.assertEqual(st["percent"], 22.2)
            self.assertEqual(
                (st["shot_current"], st["shot_total"]),
                (9, 14))
            self.assertEqual(st["attempt"], 3)
            self.assertEqual(st["fail_count"], 2)
            self.assertEqual(st["fix_count"], 1)
            self.assertIn("AI待ち", st["waiting_for"])
            text = ps.format_status(st)
            self.assertIn("2/9", text)
            self.assertIn("shot: 9/14", text)

    def test_missing_is_unknown_not_zero(self):
        st = ps.read_status("/nonexistent/x.mp4")
        self.assertIn("error", st)
        self.assertIn("未確認", ps.format_status(st))


class TestHardNarrowing235(unittest.TestCase):
    def test_numeric_presentation_warn(self):
        probs = [
            "shot-002:saturation", "shot-002:contrast",
            "shot-002:bloom_opacity", "shot-002:shake",
            "shot-002:flash_brightness",
            "shot-002:cinema_bar_fraction",
            "shot-002:punch_strength",
            "shot-002:speed_ramp_slow",
            "shot-002:camera_distance_mult",
            "shot-002:camera_pitch_deg",
            "shot-002:transition_mask_seconds:9",
            "shot-002:camera_kill_moment",
            "shot-002:techniques"]
        hard, warn = ad.classify_validation_problems(
            probs, current_shot=2)
        self.assertEqual(hard, [])
        self.assertEqual(len(warn), len(probs))

    def test_physical_hard_stays(self):
        probs = [
            "shots", "shot-002:not_dict",
            "shot-002:camera_preset",
            "shot-002:target_focus",
            "shot-002:target_focus_fallback",
            "shot-002:push_in_rate_pct_per_s",
            "shot-002:subject_occupancy_target_pct"]
        hard, warn = ad.classify_validation_problems(
            probs, current_shot=2)
        self.assertEqual(hard, probs)
        self.assertEqual(warn, [])

    def test_fallback_synonym_normalised(self):
        row = {"target_focus_fallback": "killer"}
        # validation entry point normalises in place;
        # exercise via a minimal shots result
        result = {"shots": [dict(row)]}
        ad.missing_required_ai_fields(result, 1)
        self.assertEqual(
            result["shots"][0]["target_focus_fallback"],
            "killer_only")


if __name__ == "__main__":
    unittest.main()
