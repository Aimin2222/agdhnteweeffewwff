"""fix78 short music / analysis cache / timing / mismatch.

1541 Kalista run (2026-12-15): 736.9s total, plan 26.2s
against a 27s section, shot-004/005 dropped after filming,
16.2s shipped with no explicit length-mismatch line, and the
same song re-analysed from scratch every run.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import music_cache
from montage_studio.planner import (
    FPS, Preferences, adapt_preferences_for_short_music,
    duration_mismatch)
from montage_studio.production import _phase_summary


class ShortMusicAdaptationTest(unittest.TestCase):
    def test_short_section_shrinks_margins_auto_only(self):
        prefs = Preferences(scene_scope="auto")  # pre 4.0 / post 1.5
        adapted, record = adapt_preferences_for_short_music(prefs, 16.2)
        self.assertTrue(record["applied"])
        self.assertGreaterEqual(adapted.pre, 2.0)
        self.assertLess(adapted.pre, prefs.pre)
        self.assertLess(adapted.post, prefs.post)
        # ~3.4s shots instead of ~5.5s: more kills fit 16.2s.
        self.assertLess(adapted.pre + adapted.post, 4.0)

    def test_long_section_unchanged(self):
        prefs = Preferences(scene_scope="auto")
        adapted, record = adapt_preferences_for_short_music(prefs, 27.0)
        self.assertFalse(record["applied"])
        self.assertEqual(adapted, prefs)

    def test_explicit_scope_unchanged(self):
        prefs = Preferences(scene_scope="kill")
        adapted, record = adapt_preferences_for_short_music(prefs, 16.2)
        self.assertFalse(record["applied"])
        self.assertEqual(adapted, prefs)

    def test_lead_in_floor_kept(self):
        prefs = Preferences(scene_scope="auto", pre=2.2, post=1.0)
        adapted, record = adapt_preferences_for_short_music(prefs, 8.0)
        self.assertGreaterEqual(adapted.pre, 2.0)
        self.assertGreaterEqual(adapted.post, 0.8)


class DurationMismatchTest(unittest.TestCase):
    def _plan(self, seconds):
        return {"duration_frames": int(seconds * FPS)}

    def test_truncated_output_warns(self):
        record = duration_mismatch(self._plan(16.2), 27.0)
        self.assertIn("尺が合いません", record["warning"])
        self.assertEqual(record["actual_seconds"], 16.2)

    def test_matching_length_quiet(self):
        self.assertEqual(
            duration_mismatch(self._plan(26.2), 27.0)["warning"], "")

    def test_short_section_itself_not_mismatch(self):
        self.assertEqual(
            duration_mismatch(self._plan(15.4), 16.2)["warning"], "")

    def test_longer_than_music_warns(self):
        record = duration_mismatch(self._plan(30.0), 27.0)
        self.assertIn("BGMが", record["warning"])


class MusicCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.song = Path(self.tmp.name) / "song.mp3"
        self.song.write_bytes(b"fake-audio-v1")
        env = mock.patch.dict(os.environ, {
            "MONTAGE_MUSIC_CACHE_DIR": str(Path(self.tmp.name) / "cache"),
            "MONTAGE_MUSIC_CACHE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def test_round_trip_and_params_separation(self):
        params = {"start": 22.0, "seconds": 27.0}
        self.assertIsNone(music_cache.cache_get(
            self.song, "beat_this_analysis", params))
        self.assertTrue(music_cache.cache_put(
            self.song, "beat_this_analysis", params,
            {"beats": [0.5, 1.0], "energy": [0.1]}))
        got = music_cache.cache_get(
            self.song, "beat_this_analysis", params)
        self.assertEqual(got["beats"], [0.5, 1.0])
        self.assertIsNone(music_cache.cache_get(
            self.song, "beat_this_analysis",
            {"start": 0.0, "seconds": 27.0}))

    def test_file_change_invalidates(self):
        params = {"seconds": 180.0}
        music_cache.cache_put(
            self.song, "whole_file_energy", params, {"energy": [0.5]})
        self.song.write_bytes(b"fake-audio-v2-longer")
        self.assertIsNone(music_cache.cache_get(
            self.song, "whole_file_energy", params))

    def test_disabled_cache_is_miss(self):
        with mock.patch.dict(os.environ, {"MONTAGE_MUSIC_CACHE": "0"}):
            self.assertFalse(music_cache.cache_put(
                self.song, "whole_file_energy", {}, {"energy": [0.5]}))
            self.assertIsNone(music_cache.cache_get(
                self.song, "whole_file_energy", {}))


class PhaseSummaryTest(unittest.TestCase):
    def test_music_subphases_in_summary(self):
        summary = _phase_summary({
            "prepare_seconds": 12.0,
            "music_section_seconds": 3.0,
            "music_analysis_seconds": 8.0,
            "capture_seconds": 442.9,
            "total_seconds": 736.9})
        self.assertIn("楽曲区間選択 3.0秒", summary)
        self.assertIn("ビート解析 8.0秒", summary)
        self.assertIn("合計 736.9秒", summary)


if __name__ == "__main__":
    unittest.main()
