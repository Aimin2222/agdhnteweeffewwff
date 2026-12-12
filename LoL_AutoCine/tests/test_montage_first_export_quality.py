"""First-export quality fixes (PC test 2026-12-11).

Aimin's review of the first end-to-end export: assist scenes were
included despite kill-scenes-only, gameplay footage was only an
instant (3D camera dominated), full-frame orange appeared, the
camera was jerky, and a +0.742s take overshoot truncated the
montage.  Synthetic data only; no real player names.
"""
from __future__ import annotations

import unittest

from montage_studio.auto_judgment import _shot_effects
from montage_studio.capture_bridge import _FINALE_PARAMS, _SCENE_PARAMS
from montage_studio.planner import FPS, Impact, Preferences, Sync, make_plan
from montage_studio.production_render import _effect_filters, cutaway_ranges, protected_ranges

SYNC = Sync(0.0, 10.0, 960.0, 970.0)
VIDEO_FRAMES = 970 * FPS
BEATS = [0.5 * k for k in range(120)]


def _impacts():
    rows = [(250.0, "assist"), (430.0, "kill"), (700.0, "assist"),
            (800.0, "kill")]
    return [Impact(str(i + 1), t, round((t + 10.0) * FPS), role)
            for i, (t, role) in enumerate(rows)]


class AssistExclusionTests(unittest.TestCase):
    def test_assists_excluded_by_default(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS, 60 * FPS)
        roles = [e["role"] for s in plan["shots"] for e in s["events"]]
        self.assertEqual(roles, ["kill", "kill"])

    def test_assists_included_only_when_enabled(self):
        plan = make_plan(_impacts(), SYNC, VIDEO_FRAMES, BEATS, 60 * FPS,
                         preferences=Preferences(include_assists=True))
        roles = [e["role"] for s in plan["shots"] for e in s["events"]]
        self.assertEqual(roles.count("assist"), 2)
        self.assertEqual(roles.count("kill"), 2)

    def test_include_assists_must_be_bool(self):
        with self.assertRaises(Exception):
            Preferences(include_assists="yes")


class ProtectedRangeTests(unittest.TestCase):
    def _shot(self):
        # 3.6s shot, kill anchor at 2.0s (frame 120).
        return {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}

    def test_gameplay_protected_one_second_each_side(self):
        self.assertEqual(protected_ranges(self._shot()), [(48, 204)])  # -1.2s/+1.4s protection

    def test_cutaway_only_outer_parts(self):
        ranges = cutaway_ranges(self._shot())
        self.assertEqual(ranges, [(0, 48)])  # short tail blink removed; tail stays recording
        gameplay = 120
        filmed = sum(b - a for a, b in ranges)
        self.assertGreater(gameplay, filmed)


class OrangeEffectTests(unittest.TestCase):
    def test_auto_effects_have_no_vr_light_leak(self):
        for tier in ("quiet", "medium", "hot"):
            for index in range(4):
                effects = _shot_effects(tier, 0.5, index, False, False)
                self.assertNotIn("vr_light_leak", effects)

    def test_vr_light_leak_mix_capped(self):
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        filters = _effect_filters({"vr_light_leak": 1.0}, shot, (1920, 1080))
        joined = " ".join(filters)
        self.assertIn("mix=0.100", joined)

    def test_flash_and_motion_weaker(self):
        medium = _shot_effects("medium", 1.0, 0, False, False)
        # One punctuation only, and motion-camera shake is out
        # of the auto vocabulary entirely.
        self.assertEqual(set(medium), {"flash"})
        self.assertLessEqual(medium["flash"], 0.18)
        self.assertNotIn("motion_camera", medium)
        # Rendered flash amplitude is capped at 0.12, gated to
        # kill+0.10s .. kill+0.45s (kill at 2.0s here).
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        joined = " ".join(_effect_filters(
            {"flash": medium["flash"]}, shot, (1920, 1080)))
        self.assertIn("0.120*exp(-25*", joined)
        self.assertIn("between(t,2.100,2.450)", joined)


class CameraAmplitudeTests(unittest.TestCase):
    def test_scene_arc_dolly_reduced(self):
        # Gallery 20261020 proven values (Lolnam smooth 8deg, finale
        # 14deg): halving them made the orbit unreadable.
        self.assertLessEqual(_SCENE_PARAMS["lolnam_cinema"]["motion_arc"], 8.0)
        self.assertLessEqual(_SCENE_PARAMS["third"]["motion_arc"], 6.0)
        self.assertLessEqual(_FINALE_PARAMS["motion_arc"], 14.0)
        self.assertLessEqual(_FINALE_PARAMS["motion_dolly"], 5.0)


if __name__ == "__main__":
    unittest.main()


class MatchTimeContinuityTests(unittest.TestCase):
    """3D -> gameplay -> 3D must be one continuous match-time flow."""

    def test_ranges_partition_shot_without_overlap_or_gap(self):
        shot = {"output_start": 0, "output_end": 216,
                "events": [{"output_frame": 120, "role": "kill"}]}
        filmed = cutaway_ranges(shot)
        gameplay = protected_ranges(shot)
        pieces = sorted(filmed + gameplay)
        cursor = 0
        for a, b in pieces:
            self.assertEqual(a, cursor)  # no gap, no overlap, no repeat
            cursor = b
        self.assertEqual(cursor, 204)  # remaining tail frames are recording

    def test_head_offset_from_event_deltas(self):
        from montage_studio.production import _capture_head_offset
        capture = {"qa": {"event_offset_seconds": [0.024, 0.026, 0.029]}}
        self.assertAlmostEqual(_capture_head_offset(capture), 0.02633,
                               places=4)
        self.assertEqual(_capture_head_offset({}), 0.)
        self.assertEqual(_capture_head_offset(
            {"qa": {"event_offset_seconds": [2.0]}}), 1.)

    def test_capture_offset_range_validated(self):
        from montage_studio import media
        from montage_studio.production_render import _capture_offset
        self.assertEqual(_capture_offset(0.03), 0.03)
        with self.assertRaises(media.MediaError):
            _capture_offset(1.5)
        with self.assertRaises(media.MediaError):
            _capture_offset("x")
