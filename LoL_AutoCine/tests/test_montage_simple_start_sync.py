"""Simple-start sync defaults, numeric errors, and main scrolling.

The PC test found two simple-screen bugs: production start fell into
the detailed manual-anchor branch with empty fields, and step 5 was
cut off below the window with no way to scroll to it.
"""

import tempfile
import unittest

from montage_studio.desktop import (
    apply_simple_sync_values,
    project_from_fields,
)


def _values(**overrides):
    values = {
        "recording": "recording.mp4",
        "music": "music.wav",
        "events_json": "events.json",
        "aliases": "Owner",
        "input_mode": "both",
        "auto_sync": False,
        "auto_clock": False,
        "same_match": False,
        "match0": "",
        "video0": "",
        "match1": "",
        "video1": "",
        "clock_roi": "",
        "music_start": "0",
    }
    values.update(overrides)
    return values


class SimpleSyncValuesTests(unittest.TestCase):
    def test_simple_both_forces_auto_sync_with_confirmed_match(self):
        values = _values(auto_clock=True)
        needs_confirmation = apply_simple_sync_values(values, True, True)

        self.assertFalse(needs_confirmation)
        self.assertTrue(values["auto_sync"])
        self.assertFalse(values["auto_clock"])
        self.assertTrue(values["same_match"])

        project = project_from_fields(values)
        self.assertTrue(project["auto_sync"])
        self.assertNotIn("sync", project)
        self.assertNotIn("clock_ocr", project)

    def test_simple_both_unconfirmed_requests_confirmation(self):
        values = _values()
        needs_confirmation = apply_simple_sync_values(values, True, False)

        self.assertTrue(needs_confirmation)
        self.assertTrue(values["auto_sync"])
        self.assertFalse(values["same_match"])

    def test_detailed_values_are_unchanged(self):
        values = _values(auto_clock=True, clock_roi="0.4,0,0.2,0.06")
        needs_confirmation = apply_simple_sync_values(values, False, False)

        self.assertFalse(needs_confirmation)
        self.assertFalse(values["auto_sync"])
        self.assertTrue(values["auto_clock"])
        self.assertFalse(values["same_match"])

    def test_identity_input_modes_are_unchanged(self):
        for input_mode in ("recording_only", "replay_only"):
            with self.subTest(input_mode=input_mode):
                values = _values(input_mode=input_mode)
                needs_confirmation = apply_simple_sync_values(
                    values, True, False)
                self.assertFalse(needs_confirmation)
                self.assertFalse(values["auto_sync"])
                self.assertFalse(values["same_match"])


class NumericFieldErrorTests(unittest.TestCase):
    def test_empty_manual_anchors_have_japanese_error(self):
        with self.assertRaisesRegex(
                ValueError, "同期アンカー.*秒数で入力してください") as caught:
            project_from_fields(_values())
        self.assertNotIn("could not convert string to float",
                         str(caught.exception))

    def test_non_numeric_manual_anchor_has_japanese_error(self):
        values = _values(match0="60", video0="0", match1="abc", video1="30")
        with self.assertRaisesRegex(
                ValueError, "同期アンカー.*秒数で入力してください") as caught:
            project_from_fields(values)
        self.assertNotIn("could not convert string to float",
                         str(caught.exception))

    def test_empty_clock_roi_has_japanese_error(self):
        values = _values(auto_clock=True, same_match=True, clock_roi="")
        with self.assertRaisesRegex(
                ValueError, "時計OCRのROIを数値で入力してください") as caught:
            project_from_fields(values)
        self.assertNotIn("could not convert string to float",
                         str(caught.exception))

    def test_invalid_clock_roi_has_japanese_error(self):
        for roi in ("0.4,0,wide,0.06", "0.4,0,0.2"):
            with self.subTest(roi=roi):
                values = _values(
                    auto_clock=True, same_match=True, clock_roi=roi)
                with self.assertRaisesRegex(
                        ValueError, "時計OCRのROIを数値で入力してください"):
                    project_from_fields(values)


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


@unittest.skipUnless(HAS_DISPLAY,
                     "no display (run under xvfb-run for the GUI scroll test)")
class MainScrollGuiTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.geometry("780x680")
        self.root.update()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_scroll_widgets_wrap_steps_but_not_log(self):
        studio = self.studio
        self.assertEqual(str(studio._main_scrollbar.cget("orient")), "vertical")
        self.assertIs(studio._simple_frame.master, studio._main_content)
        self.assertIs(studio._files_frame.master, studio._main_content)
        self.assertIs(studio._preview_frame.master, studio._main_content)
        self.assertIsNot(studio.log.master, studio._main_content)
        self.assertIsNot(studio._status_label.master, studio._main_content)

    def test_simple_and_detailed_content_can_scroll_to_bottom(self):
        studio = self.studio
        for edit_mode in ("simple", "detailed"):
            with self.subTest(edit_mode=edit_mode):
                studio.edit_mode.set(edit_mode)
                studio.toggle_edit_mode()
                self.root.update()
                studio._refresh_main_scroll()
                self.root.update()

                self.assertGreater(
                    studio._main_content.winfo_reqheight(),
                    studio._main_scroll_canvas.winfo_height())
                self.assertTrue(studio._main_scroll_canvas.cget("scrollregion"))
                studio._main_scroll_canvas.yview_moveto(1.0)
                self.root.update_idletasks()
                self.assertGreater(
                    studio._main_scroll_canvas.yview()[0], 0.0)
                studio._main_scroll_canvas.yview_moveto(0.0)


if __name__ == "__main__":
    unittest.main()
