"""fix44: UI tidy, speed/reuse, smooth transitions, accent choice.

Synthetic data only.  Covers:
- presentation accents pruned to 1-2 by music/scene (selection
  recorded, validator round-trip);
- effect vocabulary additions (spin/wiggle/film burn fragments,
  radial blur without tmix ghosting);
- wipe transitions chosen only for hot/climax shots;
- scene transitions without tmix, assemble keyframe/maxrate help;
- segment worker count;
- music-only parent detection (same project, different music).
"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from montage_studio.auto_judgment import MAX_EFFECTS_PER_SHOT, _shot_effects
from montage_studio.direction import ADOPTED_EFFECTS, validate_style
from montage_studio.presentation import (
    build_presentation, validate_presentation)
from montage_studio.production import (
    _app_fingerprint, _music_only_parent, _segment_workers)
from montage_studio.production_render import (
    _cutaway_graph, _effect_filters, _plan_transitions,
    _raise_maxrate)


def shot(events=1):
    return {"shot_id": "shot-001", "output_start": 0,
            "output_end": 360, "anchor_output": 180,
            "events": [{"role": "kill", "output_frame": 180}
                       for _ in range(events)]}


class AccentSelectionTests(unittest.TestCase):
    def test_hot_finale_keeps_at_most_two_accents(self):
        row = {"tier": "hot", "energy": 0.95, "index": 3,
               "is_final": True, "climax_aligned": True,
               "multi_kill": True, "bpm": 160.0, "motion": 0.6}
        pres = build_presentation(shot(2), row,
                                  beat_frames=(0, 60, 120, 180, 240))
        sel = pres["selection"]
        # fix48: callout always kept outside the budget;
        # fix50: highlight skill glow too.  Finale main
        # accents still at most two.
        self.assertIn("callout", sel["chosen"])
        self.assertLessEqual(
            len([c for c in sel["chosen"]
                 if c not in ("callout", "glow_boost")]), 2)
        self.assertEqual(sel["budget"], len(sel["chosen"]))
        self.assertLessEqual(sel["budget"], 4)
        # Dropped accents are really gone from the render dict.
        if "zoom" in sel["dropped"]:
            self.assertNotIn("beat_motion", pres)
        # Callout is the kill marker: never dropped (fix48).
        self.assertNotIn("callout", sel["dropped"])
        self.assertIn("callout", pres)
        if "duck" in sel["dropped"]:
            self.assertTrue(all(
                e["depth"] == 0 and not e["stop"]
                for e in pres["audio_events"]))
        validate_presentation(pres)

    def test_non_finale_keeps_one_main_accent(self):
        row = {"tier": "hot", "energy": 0.95, "index": 1,
               "climax_aligned": True, "bpm": 160.0}
        pres = build_presentation(shot(2), row,
                                  beat_frames=(0, 60, 120, 180))
        # One main accent + always-kept callout marker (fix48)
        # + highlight skill glow (fix50, multi-kill shot).
        chosen = pres["selection"]["chosen"]
        self.assertIn("callout", chosen)
        self.assertIn("glow_boost", chosen)
        self.assertEqual(
            len([c for c in chosen
                 if c not in ("callout", "glow_boost")]), 1)
        self.assertEqual(pres["selection"]["budget"], 3)

    def test_quiet_keeps_one_accent(self):
        row = {"tier": "quiet", "energy": 0.1, "index": 0,
               "bpm": 90.0}
        pres = build_presentation(shot(), row)
        # fix54: kill flash kept outside the accent budget, so
        # quiet keeps one main accent + glow_boost.
        chosen = pres["selection"]["chosen"]
        self.assertLessEqual(
            len([c for c in chosen if c != "glow_boost"]), 1)
        validate_presentation(pres)

    def test_fast_music_effect_menu_differs(self):
        fast = _shot_effects("hot", 0.9, 1, False, False, 170.0)
        slow = _shot_effects("hot", 0.9, 1, False, False, 90.0)
        self.assertNotEqual(fast, slow)
        self.assertLessEqual(len(fast), MAX_EFFECTS_PER_SHOT)
        for effects in (fast, slow):
            for name in effects:
                self.assertIn(name, ADOPTED_EFFECTS)

    def test_effect_cap_is_two(self):
        self.assertEqual(MAX_EFFECTS_PER_SHOT, 2)


class EffectVocabularyTests(unittest.TestCase):
    def test_new_effects_render_fragments(self):
        for name, marker in (("spin_motion", "rotate="),
                             ("wiggle", "crop="),
                             ("film_burn", "eq=brightness=")):
            frags = _effect_filters({name: 0.2}, shot(), (640, 360))
            self.assertTrue(any(marker in f for f in frags), name)
            validate_style({"style": "cinematic", "grade": 0.38,
                            "accent": 0.34,
                            "effects": {name: 0.2}})

    def test_radial_blur_has_no_tmix_ghosting(self):
        frags = _effect_filters({"radial_blur": 0.2}, shot(),
                                (640, 360))
        self.assertTrue(frags)
        self.assertNotIn("tmix", ",".join(frags))

    def test_cutaway_graph_has_no_tmix(self):
        graph = _cutaway_graph([(0, 60), (300, 360)], 360)
        self.assertNotIn("tmix", graph)
        self.assertIn("overlay", graph)


class TransitionTests(unittest.TestCase):
    def test_transitions_are_short_cuts(self):
        for tier in ("quiet", "medium", "hot"):
            pres = build_presentation(
                shot(), {"tier": tier, "energy": 0.9, "index": 3,
                         "climax_aligned": True, "bpm": 160.0})
            self.assertIn(pres["transition"]["name"],
                          ("fade", "dissolve"))
            self.assertLessEqual(pres["transition"]["duration"],
                                 0.25)
            validate_presentation(pres)

    def test_plan_transitions_allow_wipes(self):
        plan = {"shots": [
                    {"shot_id": "a", "output_start": 0,
                     "output_end": 240, "anchor_output": 180},
                    {"shot_id": "b", "output_start": 240,
                     "output_end": 480, "anchor_output": 420}],
                "auto_judgment": {"shots": [
                    {"presentation": {"transition": {
                        "name": "smoothleft", "duration": 0.58}}},
                    {"presentation": {}}]}}
        self.assertEqual(_plan_transitions(plan)[0][0],
                         "smoothleft")

    def test_raise_maxrate_replaces(self):
        args = _raise_maxrate(
            ["-c:v", "h264_nvenc", "-maxrate", "22M",
             "-bufsize", "44M"], "30M", "60M")
        self.assertEqual(args.count("-maxrate"), 1)
        self.assertIn("30M", args)
        self.assertNotIn("22M", args)


class SpeedReuseTests(unittest.TestCase):
    def test_segment_workers(self):
        with mock.patch.dict(os.environ,
                             {"MONTAGE_SEGMENT_WORKERS": "1"}):
            self.assertEqual(_segment_workers(8), 1)
        with mock.patch.dict(os.environ,
                             {"MONTAGE_SEGMENT_WORKERS": "99"}):
            self.assertEqual(_segment_workers(8), 4)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MONTAGE_SEGMENT_WORKERS", None)
            self.assertEqual(_segment_workers(8), 2)
            self.assertEqual(_segment_workers(1), 1)

    def test_music_only_parent_detection(self):
        import json
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "20260101-0000_Test_montage.autocine"
            root.mkdir()
            project = {"recording": "/x/rec.mp4",
                       "music": "/x/old.mp3",
                       "input_mode": "both"}
            (root / "manifest.json").write_text(json.dumps({
                "project": project,
                # fix55: reuse requires the current app stamp.
                "app_fingerprint": _app_fingerprint(),
                "direction": {"effects_mode": "auto",
                              "requested": {"callout": True}}}),
                encoding="utf-8")
            out = Path(tmp) / "20260101-0100_Test_montage.mp4"
            new = dict(project, music="/x/new.mp3")
            found = _music_only_parent(out, new, None, True, True,
                                       None)
            self.assertEqual(found, root / "manifest.json")
            # Same music -> normal production, no reuse.
            self.assertIsNone(_music_only_parent(
                out, project, None, True, True, None))
            # Different recording -> no reuse.
            other = dict(new, recording="/x/other.mp4")
            self.assertIsNone(_music_only_parent(
                out, other, None, True, True, None))
            # Excluded kills -> no reuse (plan would differ).
            self.assertIsNone(_music_only_parent(
                out, new, None, True, True, [1]))


if __name__ == "__main__":
    unittest.main()
