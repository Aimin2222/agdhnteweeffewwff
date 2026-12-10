"""Regression tests for dor sync anchors at the recording boundary.

The PC failure was ``sync anchor outside video duration`` even though
dor.gg JSON loading succeeded.  A frame boundary such as
58477/60 = 974.616666... rounds upward to 974.616667 at six decimal
places, which is past prepare()'s frame boundary.  compute_sync()
moves such an end anchor one frame inward (match1 by the same
amount), and the GUI field writer uses round-trip precision whenever
six decimals would change the value.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.desktop import _anchor_field_text
from montage_studio.dor_flow import compute_sync
from montage_studio.planner import FPS, PlanError


class DorAnchorBoundaryTests(unittest.TestCase):
    def test_repeating_frame_boundary_stays_inside_recording(self):
        duration = 58477 / FPS
        # The old six-decimal field representation really did cross
        # prepare()'s boundary for this duration.
        self.assertGreater(float(f"{duration:.6f}"),
                           int(duration * FPS + 1e-6) / FPS)

        offset, sync, anchors = compute_sync(duration, duration - 10.45)

        self.assertEqual(anchors["video1"], 58476 / FPS)
        self.assertAlmostEqual(offset, 10.45, places=12)
        self.assertAlmostEqual(anchors["video1"] - anchors["match1"],
                               offset, places=12)
        self.assertAlmostEqual(anchors["video0"] - anchors["match0"],
                               offset, places=12)
        self.assertAlmostEqual(sync.to_video(anchors["match1"]),
                               anchors["video1"], places=12)

        boundary = int(duration * FPS + 1e-6) / FPS
        for text in (f"{anchors['video1']:.6f}",
                     _anchor_field_text(anchors["video1"])):
            self.assertLessEqual(float(text), boundary)
        self.assertEqual(float(_anchor_field_text(anchors["video1"])),
                         anchors["video1"])

    def test_all_anchor_fields_round_trip(self):
        duration = 58477 / FPS
        _offset, _sync, anchors = compute_sync(
            duration, duration - 10.45123456789)
        for value in anchors.values():
            self.assertEqual(float(_anchor_field_text(value)), value)

    def test_concise_field_text_is_kept_when_exact(self):
        self.assertEqual(_anchor_field_text(0.0), "0.000000")
        self.assertEqual(_anchor_field_text(8.5), "8.500000")
        self.assertEqual(_anchor_field_text(611.0), "611.000000")

    def test_too_short_recording_still_stops(self):
        with self.assertRaises(PlanError):
            compute_sync(4.0, 3.0)


if __name__ == "__main__":
    unittest.main()
