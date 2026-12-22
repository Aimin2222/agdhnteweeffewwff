"""fix166: safe generation-time shortening.

montage_40 vs 39 (+896s): filming +380 (three >=14s
segments filmed twice, 56s file grace burned with no file),
ai_master +277 (mostly GPU tok/s slowdown), render +239.
Implemented here only where quality/AI judgment cannot
change: film grace fail-fast when no file appears, and a
glitch-classification cache keyed by path+size+mtime.
"""
import inspect
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc
from montage_studio import replay_film as rf


class TestFilmGraceFailFast(unittest.TestCase):
    def test_failfast_present_in_film_shot(self):
        src = inspect.getsource(rf._record_sequence)
        self.assertIn("FILM-GRACE-FAILFAST", src)
        self.assertIn("_recording_done_at", src)
        # only when no file exists at all; a flushing file
        # still gets the full grace
        self.assertIn("size < 0", src)


class TestGlitchCache(unittest.TestCase):
    def test_cache_roundtrip_and_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.webm"
            src.write_bytes(b"x" * 2048)
            out = Path(tmp) / "montage_99_replayonly.mp4"
            key = oc._glitch_cache_key(src)
            self.assertIsNotNone(key)
            cache = {key: {"cls": {"strong": [3],
                                   "weak": [],
                                   "promoted": [],
                                   "candidates": [],
                                   "dominant_phase": None},
                           "frames": 100}}
            oc._glitch_cache_store(out, cache)
            loaded = oc._glitch_cache_load(out)
            self.assertEqual(loaded[key]["frames"], 100)
            self.assertEqual(
                loaded[key]["cls"]["strong"], [3])
            # changed file -> different key (no stale reuse)
            src.write_bytes(b"y" * 4096)
            self.assertNotEqual(oc._glitch_cache_key(src),
                                key)


if __name__ == "__main__":
    unittest.main()
