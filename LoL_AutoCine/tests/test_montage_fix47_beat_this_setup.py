"""fix47: Beat This! one-click setup (isolated venv + worker).

Synthetic fixtures only: no network, no torch, no real download.
The setup runner/worker seams simulate pip and inference.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import beat_this_env, optional_tools
from montage_studio.optional_tools import analyze_beat_this

FFMPEG = shutil.which("ffmpeg")
ROOT = Path(__file__).resolve().parent.parent


def _fake_ready(root):
    python = beat_this_env.venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    beat_this_env.marker_path(root).parent.mkdir(
        parents=True, exist_ok=True)
    beat_this_env.marker_path(root).write_text(json.dumps({
        "schema": beat_this_env.SCHEMA, "checkpoint": "final0",
        "versions": {"torch": "2.0.0+cpu"}}), encoding="utf-8")
    return root


class StatusDisplayTest(unittest.TestCase):
    def test_not_installed_then_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    beat_this_env.status(root)["state"],
                    "not_installed")
                self.assertIn("従来推定",
                              beat_this_env.display_text(
                                  beat_this_env.status(root)))
                _fake_ready(root)
                self.assertEqual(
                    beat_this_env.status(root)["state"], "ready")
                self.assertEqual(
                    beat_this_env.display_text(
                        beat_this_env.status(root)),
                    "音ハメ：Beat This!（導入済み）")
                self.assertIn("前回の制作で使用",
                              beat_this_env.display_text(
                                  beat_this_env.status(root),
                                  last_used=True))
                self.assertIn("従来推定",
                              beat_this_env.display_text(
                                  beat_this_env.status(root),
                                  last_used=False))

    def test_incomplete_and_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            python = beat_this_env.venv_python(root)
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    beat_this_env.status(root)["state"], "incomplete")
            with patch.dict(os.environ,
                            {"MONTAGE_BEAT_THIS": "0"}, clear=True):
                self.assertIn("無効化",
                              beat_this_env.display_text())


class InstallCommandsTest(unittest.TestCase):
    def test_cpu_torch_then_beat_this_no_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            commands = beat_this_env.install_commands(
                root, base_python="python")
            self.assertEqual(commands[0][:3],
                             ["python", "-m", "venv"])
            torch_cmd = commands[1]
            self.assertIn("torch", torch_cmd)
            self.assertIn("torchaudio", torch_cmd)
            self.assertEqual(
                torch_cmd[torch_cmd.index("--index-url") + 1],
                "https://download.pytorch.org/whl/cpu")
            self.assertIn("beat-this", commands[2])
            for package in ("tqdm", "einops", "soxr",
                            "rotary-embedding-torch"):
                self.assertIn(package, commands[2])
            # No CUDA index, no shell strings anywhere.
            flat = [arg for cmd in commands for arg in cmd]
            self.assertFalse(any("cu1" in arg for arg in flat))


class RunSetupTest(unittest.TestCase):
    def _runner(self, root, fail_at=None):
        calls = []

        def runner(argv, progress):
            calls.append(argv)
            if fail_at is not None and len(calls) == fail_at:
                return 1
            if argv[1:3] == ["-m", "venv"]:
                python = beat_this_env.venv_python(root)
                python.parent.mkdir(parents=True, exist_ok=True)
                python.write_text("", encoding="utf-8")
            return 0
        return runner, calls

    def _worker(self, wav, config, *, root=None, timeout=None):
        self.assertTrue(Path(wav).is_file())
        self.assertEqual(config["beat_this_checkpoint"], "final0")
        self.assertEqual(config["beat_this_device"], "cpu")
        beats = [i * 0.5 for i in range(16)]
        return beats, [0.0, 2.0, 4.0, 6.0], {
            "ok": True, "versions": {"torch": "2.0.0+cpu"}}

    def test_setup_writes_marker_and_skips_when_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            runner, calls = self._runner(root)
            with patch.dict(os.environ, {}, clear=True):
                result = beat_this_env.run_setup(
                    root=root, runner=runner, worker=self._worker)
                self.assertEqual(result["state"], "ready")
                self.assertEqual(len(calls), 3)
                marker = json.loads(
                    beat_this_env.marker_path(root).read_text(
                        encoding="utf-8"))
                self.assertEqual(marker["checkpoint"], "final0")
                # Second run: no commands at all.
                runner2, calls2 = self._runner(root)
                beat_this_env.run_setup(
                    root=root, runner=runner2, worker=self._worker)
                self.assertEqual(calls2, [])

    def test_setup_failure_no_marker_japanese(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            runner, _calls = self._runner(root, fail_at=2)
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(
                        beat_this_env.BeatThisSetupError) as ctx:
                    beat_this_env.run_setup(
                        root=root, runner=runner,
                        worker=self._worker)
            self.assertIn("従来推定", str(ctx.exception))
            self.assertFalse(
                beat_this_env.marker_path(root).exists())

    def test_disabled_skips_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "beat_this"
            runner, calls = self._runner(root)
            with patch.dict(os.environ,
                            {"MONTAGE_BEAT_THIS": "0"}, clear=True):
                beat_this_env.run_setup(
                    root=root, runner=runner, worker=self._worker)
            self.assertEqual(calls, [])


class WorkerProtocolTest(unittest.TestCase):
    def test_analyze_via_worker_parses_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fake_ready(Path(tmp) / "beat_this")
            seen = {}

            def fake_run(argv, **kwargs):
                seen["argv"] = argv
                seen["env"] = kwargs["env"]
                request = json.loads(kwargs["input"])
                self.assertEqual(request["checkpoint"], "final0")
                return subprocess.CompletedProcess(
                    argv, 0,
                    stdout='noise\n{"ok": true, "beats": [0.0, 0.5],'
                           ' "downbeats": [0.0]}\n',
                    stderr="")
            beats, downbeats, _ = beat_this_env.analyze_via_worker(
                "music.wav", {}, root=root, runner=fake_run)
            self.assertEqual(beats, [0.0, 0.5])
            self.assertEqual(downbeats, [0.0])
            self.assertIn("beat_this_worker", seen["argv"][-1])
            self.assertTrue(
                seen["env"]["TORCH_HOME"].endswith("torch_home"))

    def test_worker_failure_raises_setup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fake_ready(Path(tmp) / "beat_this")

            def fake_run(argv, **kwargs):
                return subprocess.CompletedProcess(
                    argv, 1,
                    stdout='{"ok": false, "error": "boom"}\n',
                    stderr="")
            with self.assertRaises(
                    beat_this_env.BeatThisSetupError):
                beat_this_env.analyze_via_worker(
                    "music.wav", {}, root=root, runner=fake_run)


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class AnalyzeBeatThisWorkerPathTest(unittest.TestCase):
    def test_ready_venv_worker_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp) / "music.wav"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=440:duration=8", str(music)],
                check=True)
            beats = [i * 0.5 for i in range(16)]
            with patch.object(
                    beat_this_env, "status",
                    return_value={"state": "ready"}), \
                    patch.object(
                        beat_this_env, "analyze_via_worker",
                        return_value=(beats, [0.0, 2.0, 4.0, 6.0],
                                      {"ok": True})) as worker:
                result, report = analyze_beat_this(
                    music, FFMPEG, 8.0, 0.0, {"beat_this": True})
            self.assertEqual(report["status"], "USED")
            self.assertIn("venv", report["reason"])
            self.assertEqual(len(result["downbeats"]), 4)
            worker.assert_called_once()

    def test_worker_failure_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp) / "music.wav"
            subprocess.run(
                [FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=440:duration=8", str(music)],
                check=True)
            with patch.object(
                    beat_this_env, "status",
                    return_value={"state": "ready"}), \
                    patch.object(
                        beat_this_env, "analyze_via_worker",
                        side_effect=beat_this_env.BeatThisSetupError(
                            "boom")):
                result, report = analyze_beat_this(
                    music, FFMPEG, 8.0, 0.0, {"beat_this": True})
            self.assertIsNone(result)
            self.assertEqual(report["status"], "FAILED")


class LauncherTest(unittest.TestCase):
    def test_bat_runs_setup_non_fatally(self):
        bat = (ROOT / "START_MONTAGE_STUDIO.bat").read_text(
            encoding="utf-8")
        self.assertIn("montage_studio.beat_this_env --setup", bat)
        # Setup failure must not exit the launcher.
        setup_block = bat.split("beat_this_env --setup", 1)[1]
        setup_block = setup_block.split("--gui", 1)[0]
        self.assertNotIn("exit", setup_block)


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_has_display(), "no display (xvfb-run)")
class GuiEngineLineTest(unittest.TestCase):
    def test_engine_line_and_button_visible(self):
        import tkinter as tk
        from montage_studio.desktop import Studio
        with tempfile.TemporaryDirectory() as tmp:
            env = {"MONTAGE_BEAT_THIS_ENV_DIR": str(
                Path(tmp) / "beat_this")}
            with patch.dict(os.environ, env, clear=False):
                root = tk.Tk()
                root.withdraw()
                try:
                    studio = Studio(root, projects_dir=tmp)
                    root.update_idletasks()
                    self.assertTrue(
                        studio.beat_engine_status.get().startswith(
                            "音ハメ：従来推定"))
                    self.assertIn(
                        "導入", studio.beat_setup_btn.cget("text"))
                    self.assertEqual(
                        str(studio.beat_setup_btn.cget("state")),
                        "normal")
                finally:
                    root.destroy()


if __name__ == "__main__":
    unittest.main()
