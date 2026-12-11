"""ROFL launch order: LCU -> LeagueClient.exe direct -> association.

Regression for the real-machine failure (2026-12-11): loading a
replay fell through to Windows association launch (os.startfile),
and because .rofl has no association on that machine Windows showed
the "which app do you want to open this with" dialog.  The LCU watch
call also passed the whole file stem ("JP1-616559547") as gameId,
while the endpoint expects the numeric match id, and swallowed the
failure reason.

Synthetic data only; no real player names.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import launcher
from core.launcher import _game_id_candidates, watch_replay
from core.paths import league_client_exe


class LauncherRoflTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.lol_dir = root / "League of Legends"
        self.lol_dir.mkdir()
        self.rofl = root / "JP1-616559547.rofl"
        self.rofl.write_bytes(b"rofl")

    def tearDown(self):
        self._tmp.cleanup()

    def _make_exe(self):
        exe = self.lol_dir / "LeagueClient.exe"
        exe.write_bytes(b"exe")
        return exe

    def test_game_id_candidates_numeric_first(self):
        self.assertEqual(_game_id_candidates(Path("JP1-616559547.rofl")),
                         ["616559547", "JP1-616559547"])
        self.assertEqual(_game_id_candidates(Path("616559547.rofl")),
                         ["616559547"])
        self.assertEqual(_game_id_candidates(Path("custom.rofl")),
                         ["custom"])

    def test_league_client_exe_lookup(self):
        self.assertIsNone(league_client_exe(self.lol_dir))
        exe = self._make_exe()
        self.assertEqual(league_client_exe(self.lol_dir), exe)
        self.assertIsNone(league_client_exe(None))

    def test_lcu_success_uses_numeric_game_id(self):
        calls = []

        def fake_lcu(lol_dir, method, path, body=None):
            calls.append((method, path, body))
            return None

        with patch.object(launcher, "_lcu", fake_lcu), \
                patch.object(launcher.subprocess, "Popen") as popen:
            method = watch_replay(self.lol_dir, self.rofl)
        self.assertEqual(method, "LCU")
        self.assertEqual(
            calls,
            [("POST", "/lol-replays/v1/rofls/616559547/watch",
              {"componentType": "replay-button"})])
        popen.assert_not_called()

    def test_lcu_failure_falls_back_to_direct_client_launch(self):
        exe = self._make_exe()

        def failing_lcu(lol_dir, method, path, body=None):
            raise RuntimeError("LCU が HTTP 404 を返しました")

        with patch.object(launcher, "_lcu", failing_lcu), \
                patch.object(launcher.subprocess, "Popen") as popen, \
                patch.object(launcher.os, "startfile",
                             create=True) as startfile:
            method = watch_replay(self.lol_dir, self.rofl)
        self.assertTrue(method.startswith("クライアント直接起動"))
        # The LCU failure reason is kept, not swallowed.
        self.assertIn("HTTP 404", method)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [str(exe), str(self.rofl)])
        self.assertEqual(kwargs["cwd"], str(self.lol_dir))
        startfile.assert_not_called()

    def test_direct_launch_failure_falls_back_to_association(self):
        self._make_exe()

        def failing_lcu(lol_dir, method, path, body=None):
            raise RuntimeError("LCU に接続できませんでした")

        with patch.object(launcher, "_lcu", failing_lcu), \
                patch.object(launcher.subprocess, "Popen",
                             side_effect=OSError("起動できません")), \
                patch.object(launcher.sys, "platform", "win32"), \
                patch.object(launcher.os, "startfile",
                             create=True) as startfile:
            method = watch_replay(self.lol_dir, self.rofl)
        self.assertTrue(method.startswith("関連付け起動"))
        self.assertIn("LCU起動に失敗", method)
        self.assertIn("クライアント直接起動に失敗", method)
        # Guidance for the Windows "which app" dialog.
        self.assertIn("どのアプリで開きますか", method)
        startfile.assert_called_once_with(str(self.rofl))

    def test_no_exe_no_association_raises_with_reasons(self):
        def failing_lcu(lol_dir, method, path, body=None):
            raise RuntimeError("LCU が HTTP 404 を返しました")

        with patch.object(launcher, "_lcu", failing_lcu), \
                patch.object(launcher.sys, "platform", "linux"):
            with self.assertRaises(RuntimeError) as ctx:
                watch_replay(self.lol_dir, self.rofl)
        message = str(ctx.exception)
        self.assertIn("HTTP 404", message)
        self.assertIn("LeagueClient.exe が見つかりません", message)

    def test_missing_lol_dir_uses_association_with_guidance(self):
        with patch.object(launcher.sys, "platform", "win32"), \
                patch.object(launcher.os, "startfile",
                             create=True) as startfile:
            method = watch_replay(None, self.rofl)
        self.assertTrue(method.startswith("関連付け起動"))
        self.assertIn("インストール先が見つかりません", method)
        self.assertIn("どのアプリで開きますか", method)
        startfile.assert_called_once_with(str(self.rofl))

    def test_missing_rofl_raises(self):
        with self.assertRaises(FileNotFoundError):
            watch_replay(self.lol_dir, self.rofl.with_name("nope.rofl"))


if __name__ == "__main__":
    unittest.main()
