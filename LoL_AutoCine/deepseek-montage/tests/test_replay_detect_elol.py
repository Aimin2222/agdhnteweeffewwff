# -*- coding: utf-8 -*-
"""replay_detect の E:\\lol 追加フォルダー・gameId 照合の単体テスト。

一時フォルダーのみを使用し、実 Documents / 実環境変数 / 実 E:\\lol には
依存しないよう expanduser・環境変数・_EXTRA_REPLAY_DIRS を隔離する。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from montage_studio import replay_detect as rd

# setUp でパッチする前の標準値（E:\lol を含む）を保持しておく。
_DEFAULT_EXTRA_REPLAY_DIRS = tuple(rd._EXTRA_REPLAY_DIRS)


class ReplayDetectELolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.docs_replays = (
            self.home / "Documents" / "League of Legends" / "Replays")
        self.docs_replays.mkdir(parents=True)
        self.elol = self.base / "lol_extra"
        self.elol.mkdir(parents=True)

        self._orig_expanduser = os.path.expanduser
        self._orig_path_env = os.environ.get("PATH", "")

        def fake_expanduser(path):
            if path == "~":
                return str(self.home)
            return self._orig_expanduser(path)

        self._patches = [
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(os.path, "expanduser",
                              side_effect=fake_expanduser),
            mock.patch.object(rd, "_EXTRA_REPLAY_DIRS", (str(self.elol),)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def _make_rofl(self, folder, name, mtime):
        path = Path(folder) / name
        path.write_bytes(b"RIOT")
        os.utime(path, (mtime, mtime))
        return path

    def test_extra_dirs_include_elol_and_case_extensions(self):
        """a. _EXTRA_REPLAY_DIRS に E:\\lol があり、.rofl/.ROFL が拾われる。"""
        self.assertIn(r"E:\lol", _DEFAULT_EXTRA_REPLAY_DIRS)

        low = self._make_rofl(self.elol, "JP1-100.rofl", 1_700_000_100)
        up = self._make_rofl(self.elol, "JP1-200.ROFL", 1_700_000_200)

        candidates = rd._replays_dir_candidates()
        self.assertIn(self.elol.resolve(), [c.resolve() for c in candidates]
                      if self.elol.exists() else candidates)
        self.assertTrue(
            any(os.path.normcase(str(c)) == os.path.normcase(str(self.elol))
                for c in candidates))

        recent = [p.resolve() for p in rd.list_recent_replays()]
        self.assertIn(low.resolve(), recent)
        self.assertIn(up.resolve(), recent)
        # 新しい順
        self.assertEqual(recent[0], up.resolve())

    def test_b_game_id_match_prefers_elol_and_newer_duplicate(self):
        """b. gameId 一致は E 側優先、両フォルダー一致時は新しい方。"""
        # Documents 側に古い別試合ファイル
        self._make_rofl(self.docs_replays, "JP1-111111111.rofl",
                        1_700_000_100)
        # E 側に gameId 一致ファイル
        match_e = self._make_rofl(self.elol, "JP1-222222222.rofl",
                                  1_700_000_200)
        recent = rd.list_recent_replays()
        path, basis = rd.match_rofl(recent, 222222222)
        self.assertEqual(basis, "lcu_game_id")
        self.assertEqual(Path(path).resolve(), match_e.resolve())

        res = rd.detect_current_replay(
            playback={"length": 120.0}, recent=recent,
            game_id=222222222)
        self.assertTrue(res["running"])
        self.assertEqual(res["basis"], "lcu_game_id")
        self.assertEqual(Path(res["rofl_path"]).resolve(),
                         match_e.resolve())

        # 同じ gameId が両フォルダーにあり、E 側が新しい
        old_docs = self._make_rofl(self.docs_replays,
                                   "JP1-333333333.rofl", 1_700_000_300)
        new_e = self._make_rofl(self.elol, "JP1-333333333.rofl",
                                1_700_000_400)
        recent2 = rd.list_recent_replays()
        path2, basis2 = rd.match_rofl(recent2, 333333333)
        self.assertEqual(basis2, "lcu_game_id")
        self.assertEqual(Path(path2).resolve(), new_e.resolve())
        self.assertNotEqual(Path(path2).resolve(), old_docs.resolve())

    def test_c_game_id_no_match_does_not_fallback_to_latest(self):
        """c. gameId 取れて一致なしなら最新へ落とさず no_match。"""
        old = self._make_rofl(self.docs_replays, "JP1-444444444.rofl",
                              1_700_000_100)
        recent = rd.list_recent_replays()
        self.assertIn(old.resolve(), [p.resolve() for p in recent])

        path, basis = rd.match_rofl(recent, 999999999)
        self.assertIsNone(path)
        self.assertEqual(basis, "game_id_no_match")

        res = rd.detect_current_replay(
            playback={"length": 90.0}, recent=recent,
            game_id=999999999)
        self.assertTrue(res["running"])
        self.assertIsNone(res["rofl_path"])
        self.assertEqual(res["basis"], "game_id_no_match")

    def test_d_no_game_id_uses_global_latest(self):
        """d. gameId なしは全フォルダー統合の最新（E の新ファイル）。"""
        docs_old = self._make_rofl(self.docs_replays,
                                   "JP1-555555555.rofl", 1_700_000_100)
        e_new = self._make_rofl(self.elol, "JP1-666666666.rofl",
                                1_700_000_500)
        recent = rd.list_recent_replays()
        self.assertGreater(len(recent), 1)
        self.assertEqual(Path(recent[0]).resolve(), e_new.resolve())

        path, basis = rd.match_rofl(recent, None)
        self.assertEqual(basis, "latest_rofl")
        self.assertEqual(Path(path).resolve(), e_new.resolve())
        self.assertNotEqual(Path(path).resolve(), docs_old.resolve())

        with mock.patch.object(rd, "current_game_id", return_value=None):
            res = rd.detect_current_replay(
                playback={"length": 60.0}, recent=recent, game_id=None)
        self.assertTrue(res["running"])
        self.assertEqual(res["basis"], "latest_rofl")
        self.assertEqual(Path(res["rofl_path"]).resolve(),
                         e_new.resolve())

    def test_e_missing_extra_dir_and_bad_env_paths_are_safe(self):
        """e. 存在しない E / 相対・存在しない環境変数パスでも例外なし。"""
        missing_abs = self.base / "does_not_exist_dir"
        with mock.patch.object(
                rd, "_EXTRA_REPLAY_DIRS",
                (str(self.base / "missing_elol"),)), \
                mock.patch.dict(
                    os.environ,
                    {"MONTAGE_REPLAY_DIRS": os.pathsep.join([
                        "relative\\replays",
                        str(missing_abs),
                        "",
                    ])},
                    clear=False):
            candidates = rd._replays_dir_candidates()
            # 相対パスは候補に含めない
            self.assertFalse(any(
                not Path(c).is_absolute() for c in candidates))
            self.assertFalse(any(
                os.path.normcase(str(c)) ==
                os.path.normcase("relative\\replays")
                for c in candidates))
            # 例外なく一覧取得できる
            recent = rd.list_recent_replays()
            self.assertIsInstance(recent, list)

            # 実在ファイルは引き続き拾える
            ok = self._make_rofl(self.docs_replays, "JP1-777.rofl",
                                 1_700_000_100)
            recent2 = [p.resolve() for p in rd.list_recent_replays()]
            self.assertIn(ok.resolve(), recent2)

    def test_f_not_running_returns_none(self):
        """f. playback None / length 0 は running=False, rofl_path=None。"""
        self._make_rofl(self.elol, "JP1-888.rofl", 1_700_000_100)

        with mock.patch.object(rd, "_https_json", return_value=None):
            res_none = rd.detect_current_replay(playback=None)
        self.assertFalse(res_none["running"])
        self.assertIsNone(res_none["rofl_path"])
        self.assertIsNone(res_none["basis"])

        res_zero = rd.detect_current_replay(
            playback={"length": 0}, recent=[], game_id=123)
        self.assertFalse(res_zero["running"])
        self.assertIsNone(res_zero["rofl_path"])
        self.assertIsNone(res_zero["basis"])

    def test_g_ui_source_has_display_labels(self):
        """g. UI ソースに表示区分の文言が含まれる（import なし）。"""
        ui_path = ROOT / "montage_studio" / "one_click_ui.py"
        text = ui_path.read_text(encoding="utf-8")
        self.assertIn("gameId一致", text)
        self.assertIn("最新候補・要確認", text)
        self.assertIn("game_id_no_match", text)

    def _qt_env(self):
        # setUp の os.environ clear=True で消えた PATH を戻す
        # (PySide6 の読込が PATH を参照する)。offscreen で画面なし実行。
        return mock.patch.dict(os.environ, {
            "PATH": self._orig_path_env,
            "QT_QPA_PLATFORM": "offscreen",
        })

    def test_h_no_match_clears_auto_detected_stale_path(self):
        """h. game_id_no_match で自動検出の古いパスをクリアし生成可否も更新。
        """
        with self._qt_env():
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication([])
            self._qapp = app  # GC で破棄されないように保持
            from montage_studio import one_click_ui as ui

            class _OtherSlot:
                def __init__(self, p=""):
                    self._p = p

                def path(self):
                    return self._p

            class _Button:
                def __init__(self):
                    self.enabled = True

                def setEnabled(self, value):
                    self.enabled = bool(value)

            class _Harness:
                _on_replay_detected = ui.SimpleWindow._on_replay_detected
                _update_state = ui.SimpleWindow._update_state

                def __init__(self):
                    self._closing = False
                    self._detecting_replay = True
                    self._is_generating = False
                    self._replay_basis = "lcu_game_id"
                    self.replay_slot = ui.FileSlot(
                        "リプレイ", "*.rofl", "placeholder")
                    self.recording_slot = _OtherSlot("")
                    self.music_slot = _OtherSlot("music.mp3")
                    self.generate_btn = _Button()

                def _generating(self):
                    return self._is_generating

            h = _Harness()
            h.replay_slot._set(
                "C:/replays/JP1-111111111.rofl",
                manual=False, note="再生中を自動検出（gameId一致）")
            h._update_state()
            self.assertTrue(h.generate_btn.enabled)

            h._on_replay_detected({
                "running": True,
                "rofl_path": None,
                "basis": "game_id_no_match",
                "length": 90.0,
            })

            self.assertEqual(h.replay_slot.path(), "")
            self.assertFalse(h.replay_slot.manual)
            self.assertIsNone(h._replay_basis)
            self.assertIn(
                "一致する .rofl が見つかりません。ドロップしてください",
                h.replay_slot.text())
            # 録画も無いので、古いリプレイパスを前提に生成ボタンが
            # 有効なままにならない。
            self.assertFalse(h.generate_btn.enabled)

    def test_i_no_match_never_clears_manual_replay(self):
        """i. 手動選択パスは game_id_no_match でも消さない/上書きしない。"""
        with self._qt_env():
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication([])
            self._qapp = app
            from montage_studio import one_click_ui as ui

            class _OtherSlot:
                def __init__(self, p=""):
                    self._p = p

                def path(self):
                    return self._p

            class _Button:
                def __init__(self):
                    self.enabled = False

                def setEnabled(self, value):
                    self.enabled = bool(value)

            class _Harness:
                _on_replay_detected = ui.SimpleWindow._on_replay_detected
                _update_state = ui.SimpleWindow._update_state

                def __init__(self):
                    self._closing = False
                    self._detecting_replay = True
                    self._is_generating = False
                    self._replay_basis = "lcu_game_id"
                    self.replay_slot = ui.FileSlot(
                        "リプレイ", "*.rofl", "placeholder")
                    self.recording_slot = _OtherSlot("")
                    self.music_slot = _OtherSlot("music.mp3")
                    self.generate_btn = _Button()

                def _generating(self):
                    return self._is_generating

            h = _Harness()
            manual_path = "C:/replays/JP1-999999999.rofl"
            h.replay_slot._set(manual_path, manual=True)
            before = h.replay_slot.text()
            h._update_state()
            self.assertTrue(h.generate_btn.enabled)

            h._on_replay_detected({
                "running": True,
                "rofl_path": None,
                "basis": "game_id_no_match",
                "length": 90.0,
            })

            self.assertEqual(h.replay_slot.path(), manual_path)
            self.assertTrue(h.replay_slot.manual)
            self.assertEqual(h.replay_slot.text(), before)
            self.assertEqual(h._replay_basis, "lcu_game_id")
            self.assertTrue(h.generate_btn.enabled)


if __name__ == "__main__":
    unittest.main()
