"""PC-test feedback: simple output, plain sync labels, encode %, BPM.

Covers the five UI improvements from the 2026-12-11 PC test:
output location on the simple screen, understandable sync wording,
section 04 marked optional, encode progress percentage, and
BPM/beat-position display next to the climax detection.
"""

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from montage_studio import media
from montage_studio.climax import ClimaxResult, ClimaxState, beat_summary_text
from montage_studio.production import EncodeProgress, _scaled_progress


class FfmpegProgressParsingTests(unittest.TestCase):
    def test_out_time_us_fraction(self):
        self.assertAlmostEqual(
            media.ffmpeg_progress_fraction(
                {"out_time_us": "2500000", "frame": "150"}, 10.0), 0.25)

    def test_out_time_ms_is_microseconds(self):
        self.assertAlmostEqual(
            media.ffmpeg_progress_fraction({"out_time_ms": "5000000"}, 10.0),
            0.5)

    def test_frame_fallback_and_clamp(self):
        self.assertAlmostEqual(
            media.ffmpeg_progress_fraction({"frame": "300"}, 10.0), 0.5)
        self.assertEqual(
            media.ffmpeg_progress_fraction({"out_time_us": "99999999"}, 10.0),
            1.0)

    def test_unusable_blocks_return_none(self):
        self.assertIsNone(media.ffmpeg_progress_fraction({}, 10.0))
        self.assertIsNone(
            media.ffmpeg_progress_fraction({"frame": "x"}, 10.0))
        self.assertIsNone(
            media.ffmpeg_progress_fraction({"frame": "10"}, 0))

    def test_progress_message_floors_and_caps_at_99(self):
        self.assertEqual(
            media.encode_progress_message(42.9, "エンコード中"),
            "制作進捗 42%｜エンコード中")
        self.assertEqual(
            media.encode_progress_message(100, "最終確認中"),
            "制作進捗 99%｜最終確認中")
        self.assertEqual(
            media.encode_progress_message(-3, "準備中"),
            "制作進捗 0%｜準備中")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not available")
class MediaCallProgressTests(unittest.TestCase):
    def test_real_encode_reports_monotonic_progress_to_one(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mp4"
            media.call(
                ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-n",
                 "-f", "lavfi", "-i",
                 "testsrc2=size=320x180:rate=30:duration=2",
                 "-c:v", "libx264", "-preset", "ultrafast", str(out)],
                timeout=120, progress_fraction=seen.append,
                total_seconds=2.0)
            self.assertTrue(out.is_file())
        self.assertTrue(seen)
        self.assertEqual(seen[0], 0.0)
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual(seen, sorted(seen))

    def test_failed_encode_raises_and_never_reports_one(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mp4"
            with self.assertRaises(media.MediaError):
                media.call(
                    ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
                     "-n", "-f", "lavfi", "-i",
                     "testsrc2=size=320x180:rate=30:duration=1",
                     "-c:v", "no_such_codec_xyz", str(out)],
                    timeout=120, progress_fraction=seen.append,
                    total_seconds=1.0)
        self.assertNotIn(1.0, seen)


class EncodeProgressTests(unittest.TestCase):
    def _shots(self):
        return [
            {"output_start": 0, "output_end": 600},     # 10s
            {"output_start": 600, "output_end": 900},   # 5s
        ]

    def _percents(self, messages):
        return [int(m.split("%", 1)[0].rsplit(" ", 1)[1])
                for m in messages]

    def test_segments_weighted_by_length_and_capped(self):
        messages = []
        progress = EncodeProgress(messages.append, self._shots())
        progress.segment_start(0, 2)
        fraction = progress.segment_fraction(0, 2, 600)
        fraction(0.5)
        fraction(1.0)
        progress.segment_done(0, 2, 600)
        progress.segment_start(1, 2)
        progress.segment_fraction(1, 2, 300)(1.0)
        progress.segment_done(1, 2, 300)
        progress.assemble_message("連続BGMと実プレイ音を合成中")
        progress.assemble_fraction()(0.5)
        progress.assemble_message("最終MP4の客観品質検査中")
        progress.bundle_done()
        percents = self._percents(messages)
        self.assertEqual(percents, sorted(percents))
        self.assertEqual(percents[0], 0)
        # First segment is 2/3 of the encode weight: 85 * 2/3 = 56.
        self.assertIn(56, percents)
        self.assertEqual(percents[-1], 99)
        self.assertNotIn(100, percents)

    def test_retry_never_moves_backwards(self):
        messages = []
        progress = EncodeProgress(messages.append, self._shots())
        fraction = progress.segment_fraction(0, 2, 600)
        fraction(0.9)
        fraction(0.1)  # encoder/style retry restarts the segment
        fraction(0.5)
        percents = self._percents(messages)
        self.assertEqual(percents, sorted(percents))

    def test_scaled_progress_maps_both_orientations(self):
        messages = []
        first = _scaled_progress(messages.append, 0, 50)
        second = _scaled_progress(messages.append, 50, 50)
        first("制作進捗 99%｜エンコード中")
        first("素材を確認中")
        second("制作進捗 0%｜縦版 エンコード中")
        second("制作進捗 99%｜縦版 最終確認中")
        self.assertEqual(messages[0], "制作進捗 49%｜エンコード中")
        self.assertEqual(messages[1], "素材を確認中")
        self.assertEqual(messages[2], "制作進捗 50%｜縦版 エンコード中")
        self.assertEqual(messages[3], "制作進捗 99%｜縦版 最終確認中")


class BeatSummaryTests(unittest.TestCase):
    def test_steady_bpm_and_beat_positions(self):
        analysis = SimpleNamespace(
            bpm=120.0, beats=tuple(i * 0.5 for i in range(20)),
            tempo_map=())
        text = beat_summary_text(analysis)
        self.assertIn("BPM 120.0", text)
        self.assertIn("ビート 20個", text)
        self.assertIn("0:00.0", text)
        self.assertIn("ほか8個", text)

    def test_tempo_change_shows_map_not_one_bpm(self):
        analysis = SimpleNamespace(
            bpm=120.0, beats=(0.0, 0.5, 32.0, 32.375),
            tempo_map=((0.0, 120.0), (32.0, 160.0)))
        text = beat_summary_text(analysis)
        self.assertIn("テンポ変化あり", text)
        self.assertIn("0:00.0〜 BPM 120.0", text)
        self.assertIn("0:32.0〜 BPM 160.0", text)

    def test_section_beats_are_relative_to_section_start(self):
        analysis = SimpleNamespace(
            bpm=120.0, beats=tuple(i * 0.5 for i in range(40)),
            tempo_map=())
        text = beat_summary_text(analysis, section=(10.0, 4.0))
        self.assertIn("選択区間内：8個", text)
        self.assertIn("区間先頭から 0:00.0", text)

    def test_no_analysis_and_state_stale(self):
        self.assertIn("検出できませんでした", beat_summary_text(None))
        state = ClimaxState()
        analysis = SimpleNamespace(bpm=100.0, beats=(0.0, 0.6),
                                   tempo_map=())
        state.set_detected(
            ClimaxResult(method="NO_CLEAR_CLIMAX"), [0.1, 0.2],
            analysis=analysis)
        self.assertIn("BPM 100.0", state.beat_text())
        state.mark_stale()
        self.assertIsNone(state.analysis)
        self.assertIn("検出できませんでした", state.beat_text())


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
class PcFeedbackGuiTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.update()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def _all_texts(self):
        texts = []

        def walk(widget):
            try:
                texts.append(str(widget.cget("text")))
            except Exception:
                pass
            for child in widget.winfo_children():
                walk(child)

        walk(self.root)
        return texts

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_simple_output_shares_detailed_variable(self):
        studio = self.studio
        self.assertEqual(
            str(studio._simple_output_entry.cget("textvariable")),
            str(studio._detailed_output_entry.cget("textvariable")))
        studio.fields["output"].set("C:/videos/montage.mp4")
        self.root.update()
        self.assertEqual(studio._simple_output_entry.get(),
                         "C:/videos/montage.mp4")
        self.assertEqual(studio._detailed_output_entry.get(),
                         "C:/videos/montage.mp4")
        self.assertIn("出力先（保存場所）", self._all_texts())

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_plain_sync_and_optional_kill_labels(self):
        texts = self._all_texts()
        joined = "\n".join(texts)
        self.assertIn("02   録画と試合の時刻合わせ（同期）", joined)
        self.assertIn("試合の時刻○○秒のとき、録画の○○秒", joined)
        self.assertIn("Tesseract（文字読み取りソフト）が必要です", joined)
        self.assertIn("04   キル時刻の手動追加・修正（任意）", joined)
        self.assertIn("通常は入力不要です", joined)
        self.assertIn("スキャンで自動で分かります", joined)
        self.assertNotIn("試験版の同期情報", joined)

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_sync_help_visibility_follows_mode(self):
        studio = self.studio
        studio.auto_sync.set(True)
        studio.toggle_sync_mode()
        self.root.update()
        self.assertEqual(studio._manual_sync_help_label.grid_info(), {})
        self.assertNotEqual(studio._ocr_help_label.grid_info(), {})
        studio.auto_sync.set(False)
        studio.toggle_sync_mode()
        self.root.update()
        self.assertNotEqual(studio._manual_sync_help_label.grid_info(), {})
        self.assertEqual(studio._ocr_help_label.grid_info(), {})

    def test_progress_bar_is_fixed_and_updates_without_log_flood(self):
        studio = self.studio
        self.assertIsNot(studio.production_progress_bar.master,
                         studio._main_content)
        before = studio.log.get("1.0", "end")
        self.assertTrue(studio._handle_progress_message(
            "制作進捗 42%｜エンコード中（区間 2/5）"))
        self.assertEqual(studio.production_progress_value.get(), 42)
        self.assertIn("42%", studio.production_progress_label.get())
        self.assertEqual(studio.log.get("1.0", "end"), before)
        # Never backwards within a job; plain messages are not consumed.
        studio._handle_progress_message("制作進捗 10%｜エンコード中")
        self.assertEqual(studio.production_progress_value.get(), 42)
        self.assertFalse(studio._handle_progress_message("素材を確認中"))

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_show_climax_also_shows_bpm_and_beats(self):
        studio = self.studio
        studio.fields["music"].set("song.wav")
        studio.fields["music_start"].set("10")
        studio.fields["music_duration"].set("4")
        analysis = SimpleNamespace(
            bpm=120.0, beats=tuple(i * 0.5 for i in range(40)),
            tempo_map=())
        studio._show_climax(
            ClimaxResult(method="NO_CLEAR_CLIMAX", reason="不明瞭"),
            [0.2] * 40, analysis=analysis, music="song.wav")
        self.root.update()
        self.assertIn("BPM 120.0", studio.beat_status.get())
        self.assertIn("選択区間内：8個", studio.beat_status.get())
        self.assertGreater(len(studio.climax_canvas.find_all()), 10)
        # Changing the song clears the stale detection.
        studio.fields["music"].set("other.wav")
        self.assertIn("未検出", studio.beat_status.get())


if __name__ == "__main__":
    unittest.main()
