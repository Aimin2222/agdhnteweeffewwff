# -*- coding: utf-8 -*-
"""Camera follow: sequence keyframes must be POSTed before recording.

Regression for 2026-12-14 PC test: record_game_take alone (after a
one-time cameraAttached set) did not follow the target; montage
_record_game_side POSTs trajectory sequence keyframes first.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "LoL_AutoCine"))

from roast_app import material as rm


class FilmSegmentTest(unittest.TestCase):
    def _run(self, positions):
        calls = []
        samples = [(0.0, (0.0, 0.0, 0.0)), (8.0, (2000.0, 0.0, 0.0)),
                   (16.0, (4000.0, 0.0, 0.0))]
        sequence = {"cameraPosition": positions}
        with mock.patch(
                "montage_studio.sequence_capture.sequence_enabled",
                return_value=True), mock.patch(
                "montage_studio.live_capture._attach_for_sampling",
                return_value=(0.0, 1500.0, -1000.0)), mock.patch(
                "montage_studio.live_capture._restore_manual_camera"), \
                mock.patch(
                "montage_studio.sequence_capture.sample_target_trajectory",
                return_value=samples), mock.patch(
                "montage_studio.sequence_capture.build_sequence_keyframes",
                return_value=sequence) as build, mock.patch(
                "montage_studio.sequence_capture.post_sequence",
                side_effect=lambda api, seq: calls.append("post")), \
                mock.patch(
                "montage_studio.sequence_capture.clear_sequence",
                side_effect=lambda api: calls.append("clear")), \
                mock.patch(
                "montage_studio.game_recording.record_game_take",
                side_effect=lambda *a, **k: calls.append("record")):
            rm.film_segment(object(), object(),
                            {"start": 0.0, "end": 16.0},
                            "scene.webm", lambda line: None)
        return calls, build

    def test_sequence_posted_before_recording(self):
        positions = [{"value": {"x": x, "y": 1500, "z": -1000}}
                     for x in (0, 2000, 4000)]
        calls, build = self._run(positions)
        self.assertEqual(calls, ["post", "record", "clear"])
        plan = build.call_args[0][1]
        self.assertEqual(plan.offset_at(0), (0.0, 1500.0, -1000.0))

    def test_static_camera_keyframes_rejected(self):
        positions = [{"value": {"x": 0, "y": 1500, "z": -1000}}] * 3
        with self.assertRaises(rm.RoastMaterialError):
            self._run(positions)


if __name__ == "__main__":
    unittest.main()
