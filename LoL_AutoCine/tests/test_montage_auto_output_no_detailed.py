"""Auto output naming + detailed-editing removal (2026-12-11).

The user picks only the destination folder; the app names the
production. The detailed-editing fold is gone: one screen, automatic
settings. Synthetic data only.
"""
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio.oneclick import auto_output_path
from montage_studio.planner import PlanError

NOW = datetime(2026, 12, 11, 21, 59)


class AutoOutputPathTests(unittest.TestCase):
    def test_datetime_and_champion_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = auto_output_path(tmp, champion="Ahri", now=NOW)
            self.assertEqual(Path(out).name,
                             "20261211-2159_Ahri_montage.mp4")

    def test_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = auto_output_path(tmp, champion="Ahri", now=NOW)
            Path(first).write_bytes(b"x")
            second = auto_output_path(tmp, champion="Ahri", now=NOW)
            self.assertEqual(Path(second).name,
                             "20261211-2159_Ahri_montage_2.mp4")
            # The .autocine root alone also blocks reuse.
            Path(second).with_name(
                Path(second).stem + ".autocine").mkdir()
            third = auto_output_path(tmp, champion="Ahri", now=NOW)
            self.assertTrue(third.endswith("_montage_3.mp4"))

    def test_both_mode_shorts_sibling_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            shorts = Path(tmp) / "20261211-2159_Ahri_montage_shorts.mp4"
            shorts.write_bytes(b"x")
            out = auto_output_path(tmp, champion="Ahri",
                                   output_mode="both", now=NOW)
            self.assertTrue(out.endswith("_montage_2.mp4"))

    def test_recording_stem_fallback_and_sanitized(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = auto_output_path(tmp, champion="",
                                   recording_path="/x/my rec!.mp4",
                                   now=NOW)
            self.assertEqual(Path(out).name,
                             "20261211-2159_myrec_montage.mp4")

    def test_missing_folder_fails_loudly(self):
        with self.assertRaises(PlanError):
            auto_output_path("", champion="Ahri", now=NOW)
        with self.assertRaises(PlanError):
            auto_output_path("/nonexistent-dir-xyz", now=NOW)


class NoDetailedEditingTests(unittest.TestCase):
    def test_desktop_source_has_no_detailed_fold(self):
        src = (Path(__file__).resolve().parent.parent
               / "montage_studio" / "desktop.py").read_text(
                   encoding="utf-8")
        self.assertNotIn("詳しい設定", src)
        self.assertNotIn("_toggle_advanced", src)
        self.assertNotIn("01   素材登録", src)
        self.assertIn("保存先フォルダ", src)
        self.assertIn("askdirectory", src)


if __name__ == "__main__":
    unittest.main()
