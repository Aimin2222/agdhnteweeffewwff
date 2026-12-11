"""One-screen layout tests (combined design step 3).

Synthetic fixtures only. Run from the staging root:
    xvfb-run -a python3 tests/test_montage_one_screen.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player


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


@unittest.skipUnless(HAS_DISPLAY, "no display (run under xvfb-run)")
class OneScreenTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def _detailed_frames(self):
        studio = self.studio
        return [
            studio._files_frame, studio._sync_frame, studio._out_frame,
            studio._kill_frame, studio._climax_frame,
            studio._effects_frame, studio._output_frame,
            studio._settings_frame, studio._actions_frame,
        ]

    def _all_widget_texts(self, widget=None):
        widget = widget or self.root
        texts = []
        try:
            texts.append(str(widget.cget("text")))
        except Exception:
            pass
        for child in widget.winfo_children():
            texts.extend(self._all_widget_texts(child))
        return texts

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_initial_combined_main_and_closed_advanced(self):
        studio = self.studio
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertEqual(studio._material_current, "combined")
        self.assertEqual(studio.edit_mode.get(), "simple")
        self.assertFalse(studio.advanced_open.get())
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(studio._advanced_frame.winfo_manager(), "pack")
        self.assertEqual(studio._preview_frame.winfo_manager(), "pack")
        self.assertEqual(studio._advanced_toggle_btn.cget("text"),
                         "▶ 詳しい設定")
        for frame in self._detailed_frames():
            self.assertEqual(frame.winfo_manager(), "")
        # Both material sides and the verification step are the
        # initial main-screen flow.
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "grid")
        self.assertEqual(studio._simple_replay_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_combined_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_rec_row.winfo_manager(), "")
        self.assertEqual(studio._simple_step4_label.cget("text"),
                         "④ 楽曲を選ぶ")
        texts = self._all_widget_texts()
        self.assertNotIn("★ かんたん編集", texts)
        self.assertNotIn("⚙ 詳細編集", texts)

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_open_close_advanced_preserves_state_and_semantics(self):
        studio = self.studio
        player = Player(0, "Aki", "Aki#001", "Aki", "Ahri", "ORDER",
                        "game_character_displayname_Ahri", "Ahri")
        studio.replay_flow.players = [player]
        studio.replay_flow.selected = player
        studio.dor_flow.selected = player
        studio.dor_flow._checked = {2: False, 3: True}
        studio._dor_kill_list.insert("end", "☐ synthetic kill")
        studio._simple_kill_list.insert("end", "☑ synthetic kill")
        studio.fields["recording"].set("/tmp/recording.mp4")
        studio.fields["music"].set("/tmp/song.wav")
        studio.fields["output"].set("/tmp/out.mp4")
        studio.fields["aliases"].set("Aki, Aki#001")
        studio.output_mode.set("vertical")
        studio.effects_preset.set("キル強調")
        studio.mode.set("partial")

        studio._toggle_advanced()
        self.root.update_idletasks()
        self.assertTrue(studio.advanced_open.get())
        # Opening settings is display-only: main semantics do not
        # silently switch to the legacy detailed behaviour.
        self.assertEqual(studio.edit_mode.get(), "simple")
        self.assertEqual(studio.mode.get(), "partial")
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(studio._preview_frame.winfo_manager(), "pack")
        for frame in self._detailed_frames():
            self.assertEqual(frame.winfo_manager(), "pack")
        self.assertEqual(studio._advanced_toggle_btn.cget("text"),
                         "▼ 詳しい設定を閉じる")

        # Canonical order: main, fold header, 01-04, preview (05),
        # then 06-08/settings/actions.
        slaves = studio._main_content.pack_slaves()
        expected = [
            studio._simple_frame, studio._advanced_frame,
            studio._files_frame, studio._sync_frame, studio._out_frame,
            studio._kill_frame, studio._preview_frame,
            studio._climax_frame, studio._effects_frame,
            studio._output_frame, studio._settings_frame,
            studio._actions_frame,
        ]
        self.assertEqual(slaves, expected)

        studio._toggle_advanced()
        self.root.update_idletasks()
        self.assertFalse(studio.advanced_open.get())
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(studio._preview_frame.winfo_manager(), "pack")
        for frame in self._detailed_frames():
            self.assertEqual(frame.winfo_manager(), "")
        self.assertEqual(studio.fields["recording"].get(),
                         "/tmp/recording.mp4")
        self.assertEqual(studio.fields["music"].get(), "/tmp/song.wav")
        self.assertEqual(studio.fields["output"].get(), "/tmp/out.mp4")
        self.assertEqual(studio.fields["aliases"].get(), "Aki, Aki#001")
        self.assertEqual(studio.output_mode.get(), "vertical")
        self.assertEqual(studio.effects_preset.get(), "キル強調")
        self.assertIs(studio.replay_flow.selected, player)
        self.assertIs(studio.dor_flow.selected, player)
        self.assertEqual(studio.dor_flow._checked, {2: False, 3: True})
        self.assertEqual(studio._dor_kill_list.get(0),
                         "☐ synthetic kill")
        self.assertEqual(studio._simple_kill_list.get(0),
                         "☑ synthetic kill")

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_legacy_detailed_opens_fold_but_keeps_main_visible(self):
        studio = self.studio
        studio.edit_mode.set("detailed")
        studio.toggle_edit_mode()
        self.root.update_idletasks()
        self.assertTrue(studio._advanced_is_open())
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(studio._files_frame.winfo_manager(), "pack")

        studio._toggle_advanced()
        self.root.update_idletasks()
        self.assertEqual(studio.edit_mode.get(), "simple")
        self.assertEqual(studio.mode.get(), "auto")
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(studio._files_frame.winfo_manager(), "")

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_manual_anchor_guide_opens_advanced(self):
        studio = self.studio
        studio.auto_sync.set(True)
        studio._goto_manual_anchors()
        self.root.update_idletasks()
        self.assertTrue(studio.advanced_open.get())
        self.assertFalse(studio.auto_sync.get())
        self.assertEqual(studio._sync_frame.winfo_manager(), "pack")
        self.assertEqual(studio._simple_frame.winfo_manager(), "pack")
        self.assertIn("詳しい設定を開きました", studio.log.get("1.0", "end"))
        values = {
            "input_mode": "both", "auto_clock": False,
            "auto_sync": False, "same_match": False,
            "match0": "60", "video0": "125",
            "match1": "300", "video1": "365",
        }
        studio.material_source.set("replay")
        self.assertTrue(studio._apply_simple_sync(values))
        self.assertFalse(values["auto_sync"])
        self.assertFalse(values["auto_clock"])

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_scroll_progress_output_and_bpm_widgets_survive(self):
        studio = self.studio
        self.assertIs(studio._simple_frame.master, studio._main_content)
        self.assertIs(studio._advanced_frame.master,
                      studio._main_content)
        self.assertIs(studio._files_frame.master, studio._main_content)
        self.assertIs(studio._preview_frame.master, studio._main_content)
        self.assertIsNot(studio._progress_row.master,
                         studio._main_content)
        self.assertIsNot(studio.log.master, studio._main_content)
        self.assertEqual(
            str(studio._simple_output_entry.cget("textvariable")),
            str(studio._detailed_output_entry.cget("textvariable")))
        self.assertIs(studio._beat_status_label.master,
                      studio._climax_frame)
        self.assertIn("BPM", studio.beat_status.get())

        studio._toggle_advanced()
        self.root.update()
        studio._refresh_main_scroll()
        self.root.update()
        self.assertTrue(studio._main_scroll_canvas.cget("scrollregion"))
        studio._main_scroll_canvas.yview_moveto(1.0)
        self.root.update_idletasks()
        self.assertGreater(studio._main_scroll_canvas.yview()[0], 0.0)


if __name__ == "__main__":
    unittest.main()
