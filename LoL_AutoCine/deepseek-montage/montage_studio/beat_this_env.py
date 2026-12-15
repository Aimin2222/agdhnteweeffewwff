"""One-click Beat This! setup: isolated venv + separate-process worker.

fix47.  Aimin approved the free 200MB+ download (2026-12-13), so
Beat This! no longer needs manual pip work:

* ``START_MONTAGE_STUDIO.bat`` runs ``python -m
  montage_studio.beat_this_env --setup`` at launch.  The first run
  creates an isolated venv under ``tools/bin/beat_this/venv``,
  installs CPU-only PyTorch (+torchaudio) from the PyTorch CPU
  index, installs ``beat-this`` and its small dependencies from
  PyPI, then downloads the ``final0`` checkpoint (~78MB) by running
  the worker once on a generated click track.  Later launches see
  the marker file and skip everything in milliseconds.
* The GUI shows 音ハメ：Beat This!/従来推定 at all times and has a
  one-click setup/retry button running the same code in a thread.
* Inference runs in the venv Python as a separate process
  (``montage_studio.beat_this_worker``), so the app process never
  imports torch and a broken optional install cannot take the app
  down.  Any setup or worker failure falls back to the existing
  heuristic beat estimation; the app always starts.

Nothing here costs money: PyTorch CPU wheels, beat-this (MIT) and
the final0 checkpoint are free downloads.  Deleting
``tools/bin/beat_this`` uninstalls everything.  Opt out with
``MONTAGE_BEAT_THIS=0`` (no setup, no use) or
``MONTAGE_BEAT_THIS_SETUP=0`` (no automatic setup at launch; the
GUI button still works).

This module imports only the standard library at top level so the
launcher can run it before anything else is installed.
"""
from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "AC_MONTAGE_BEAT_THIS_ENV_V1"
CHECKPOINT = "final0"
TORCH_CPU_INDEX = "https://download.pytorch.org/whl/cpu"
# beat-this itself plus the modules its README lists; torch and
# torchaudio come from the CPU index in the previous step, so pip
# must not replace them with a CUDA build from PyPI.
# fix52: soundfile is beat_this's own fallback audio loader.  Our
# worker decodes PCM WAV itself (torchaudio >=2.9 load needs
# TorchCodec + FFmpeg shared libraries, absent on the PC), but
# soundfile covers the File2Beats fallback for non-PCM files.
# A retry of a previously failed setup re-runs these pip commands
# in the existing venv, so the broken install self-heals.
PYPI_PACKAGES = ("beat-this", "tqdm", "einops", "soxr",
                 "rotary-embedding-torch", "soundfile")


class BeatThisSetupError(RuntimeError):
    """Setup failed; the app continues with heuristic estimation."""


def env_root(root=None):
    """Directory holding venv/, torch_home/ and installed.json."""
    if root is not None:
        try:
            return Path(os.path.expandvars(
                os.path.expanduser(str(root))))
        except (TypeError, ValueError):
            pass
    override = os.environ.get("MONTAGE_BEAT_THIS_ENV_DIR", "").strip()
    if override:
        # Expand %USERPROFILE% / ~ so a hand-set override
        # does not create a literal "%USERPROFILE%" folder.
        return Path(os.path.expandvars(
            os.path.expanduser(override)))
    return APP_ROOT / "tools" / "bin" / "beat_this"


def venv_dir(root=None):
    return env_root(root) / "venv"


def torch_home(root=None):
    return env_root(root) / "torch_home"


def marker_path(root=None):
    return env_root(root) / "installed.json"


def venv_python(root=None, platform=None):
    platform = platform or sys.platform
    if platform == "win32":
        return venv_dir(root) / "Scripts" / "python.exe"
    return venv_dir(root) / "bin" / "python"


def beat_this_disabled():
    return os.environ.get("MONTAGE_BEAT_THIS", "").strip() in (
        "0", "false", "no", "off")


def auto_setup_disabled():
    return os.environ.get("MONTAGE_BEAT_THIS_SETUP", "").strip() in (
        "0", "false", "no", "off")


def status(root=None):
    """Cheap readiness check (file existence only, no imports)."""
    python = venv_python(root)
    marker = marker_path(root)
    info = {"state": "not_installed", "python": str(python),
            "root": str(env_root(root)), "checkpoint": CHECKPOINT,
            "detail": ""}
    try:
        if not python.is_file():
            return info
    except OSError:
        return info
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info["state"] = "incomplete"
        info["detail"] = "導入が途中で終わっています"
        return info
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        info["state"] = "incomplete"
        info["detail"] = "導入記録が壊れています"
        return info
    info["state"] = "ready"
    versions = data.get("versions")
    info["versions"] = versions if isinstance(versions, dict) else {}
    info["installed_at"] = data.get("installed_at", "")
    return info


def display_text(state=None, *, last_used=None):
    """Always-visible GUI line: which engine 音ハメ will use."""
    if beat_this_disabled():
        return "音ハメ：従来推定（Beat This!は無効化されています）"
    if not isinstance(state, dict):
        state = status()
    if state.get("state") == "ready":
        if last_used is True:
            return "音ハメ：Beat This!（前回の制作で使用）"
        if last_used is False:
            return ("音ハメ：従来推定（Beat This!導入済みですが"
                    "前回は使えませんでした）")
        return "音ハメ：Beat This!（導入済み）"
    if state.get("state") == "incomplete":
        return "音ハメ：従来推定（Beat This!の導入が未完了）"
    return "音ハメ：従来推定（Beat This!未導入）"


def install_commands(root=None, base_python=None):
    """The exact argv list setup runs; no shell, no user typing."""
    base_python = str(base_python or sys.executable or "python")
    python = str(venv_python(root))
    # --timeout/--retries: without them an offline first
    # launch sat in pip's default retry loop for many
    # minutes before the UI ever appeared.
    pip = [python, "-m", "pip", "install",
           "--disable-pip-version-check", "--no-input",
           "--timeout", "60", "--retries", "3"]
    return [
        [base_python, "-m", "venv", str(venv_dir(root))],
        # CPU-only torch first, from the CPU index alone: the PyPI
        # Windows wheel is also CPU, but pinning the index keeps
        # every platform free of multi-GB CUDA downloads.
        pip + ["torch", "torchaudio", "--index-url", TORCH_CPU_INDEX],
        pip + list(PYPI_PACKAGES),
    ]


def _worker_env(root=None):
    env = dict(os.environ)
    env["TORCH_HOME"] = str(torch_home(root))
    # The worker module lives in the app package; the venv Python
    # must find it without the app being pip-installed.
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(APP_ROOT) + (
        os.pathsep + existing if existing else "")
    env["PYTHONIOENCODING"] = "utf-8"
    # tqdm/progress noise stays off stdout; the worker reserves
    # stdout for one JSON line.
    env["TQDM_DISABLE"] = "1"
    return env


def _run_streaming(argv, progress, *, env=None, timeout=None):
    """Run argv, forwarding output lines to progress; return rc."""
    if not argv:
        raise BeatThisSetupError("実行するコマンドがありません")
    argv = [str(a) for a in argv]
    if not callable(progress):
        progress = lambda line: None
    if timeout is not None:
        try:
            timeout = float(timeout)
        except (TypeError, ValueError, OverflowError):
            timeout = None
        if timeout is not None and (
                not math.isfinite(timeout) or timeout <= 0):
            timeout = None
        elif timeout is not None:
            timeout = min(timeout, 7200.0)
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            env=env)
    except OSError as exc:
        # e.g. base python vanished / venv python is a broken
        # stub: setup failure, not an app crash.
        raise BeatThisSetupError(
            f"コマンドを実行できませんでした：{argv[0]}"
            f"（{type(exc).__name__}）") from exc
    timed_out = []
    timer = None
    if timeout:
        # The deadline must fire even when the child prints
        # nothing (a silent pip hang); checking only between
        # output lines would wait forever.
        def _kill():
            timed_out.append(True)
            try:
                proc.kill()
            except OSError:
                pass
        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    try:
                        progress(line)
                    except Exception:
                        pass  # a broken progress sink (closed
                        # GUI/console) must not kill setup
        rc = proc.wait()
        if timed_out:
            raise BeatThisSetupError(
                f"時間がかかりすぎたため中止しました：{argv[0]}")
        return rc
    finally:
        if timer is not None:
            timer.cancel()
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def _click_track_wav(path, seconds=8.0, rate=22050):
    """Synthetic 120 BPM click track for the setup self-test."""
    try:
        seconds = float(seconds)
        rate = int(rate)
    except (TypeError, ValueError, OverflowError):
        seconds, rate = 8.0, 22050
    if not math.isfinite(seconds) or seconds <= 0:
        seconds = 8.0
    # Caps: a corrupt seconds/rate otherwise built an
    # unbounded bytearray and OOM-killed setup.
    seconds = min(seconds, 60.0)
    rate = max(8000, min(48000, rate))
    frames = bytearray()
    for i in range(int(seconds * rate)):
        t = i / rate
        phase = t % 0.5
        value = 0
        if phase < 0.03:
            freq = 880 if int(t / 0.5) % 4 == 0 else 660
            value = int(12000 * math.sin(2 * math.pi * freq * t)
                        * (1 - phase / 0.03))
        frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes(frames))
    return path


def analyze_via_worker(audio_path, config=None, *, root=None,
                       timeout=900, runner=None):
    """Run Beat This! in the venv process; return (beats, downbeats).

    Raises BeatThisSetupError on any failure so the caller falls
    back to heuristic estimation.  ``runner`` is a test seam with
    subprocess.run's signature.
    """
    if not isinstance(config, dict):
        config = {}
    python = venv_python(root)
    try:
        python_ok = python.is_file()
    except OSError:
        python_ok = False
    if not python_ok:
        raise BeatThisSetupError("Beat This!の環境がありません")
    try:
        timeout = float(timeout)
    except (TypeError, ValueError, OverflowError):
        timeout = 900.0
    if not math.isfinite(timeout) or timeout <= 0:
        timeout = 900.0
    timeout = min(timeout, 3600.0)
    checkpoint = config.get("beat_this_checkpoint", CHECKPOINT)
    device = config.get("beat_this_device", "cpu")
    request = {
        "audio_path": str(audio_path),
        "checkpoint": str(checkpoint or CHECKPOINT)[:200],
        "device": str(device or "cpu")[:32],
    }
    argv = [str(python), "-m", "montage_studio.beat_this_worker"]
    run = runner or subprocess.run
    try:
        proc = run(argv, input=json.dumps(request),
                   capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=timeout,
                   env=_worker_env(root), cwd=str(APP_ROOT))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BeatThisSetupError(
            f"Beat This!を実行できませんでした（{type(exc).__name__}）"
        ) from exc
    stdout = getattr(proc, "stdout", "") or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    payload = None
    for line in reversed(str(stdout).strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(payload, dict) or not payload.get("ok"):
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("error", ""))[:200]
        if not detail:
            stderr = getattr(proc, "stderr", "") or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            tail = str(stderr).strip().splitlines()
            if tail:
                detail = tail[-1][:200]
        raise BeatThisSetupError(
            "Beat This!の解析に失敗しました"
            + (f"（{detail}）" if detail else ""))
    beats = payload.get("beats")
    downbeats = payload.get("downbeats")
    for name, values in (("beats", beats),
                         ("downbeats", downbeats)):
        if not isinstance(values, list) \
                or len(values) > 1_000_000 or not all(
                isinstance(v, (int, float))
                and not isinstance(v, bool)
                and math.isfinite(v) for v in values):
            raise BeatThisSetupError(
                f"Beat This!の結果（{name}）が不正です")
    return beats, downbeats, payload


def run_setup(progress=lambda line: None, *, root=None,
              base_python=None, runner=None, worker=None,
              force=False):
    """Install/verify the isolated Beat This! environment.

    Returns the status dict.  Raises BeatThisSetupError with a
    Japanese message on failure; a partial install keeps its venv
    so a retry resumes from pip's cache instead of starting over.
    ``runner``/``worker`` are test seams.
    """
    if not callable(progress):
        progress = lambda line: None
    if beat_this_disabled():
        progress("Beat This!は無効化されているため導入しません")
        return status(root)
    current = status(root)
    if current["state"] == "ready" and not force:
        progress("音ハメ：Beat This!は導入済みです")
        return current
    root_path = env_root(root)
    try:
        root_path.mkdir(parents=True, exist_ok=True)
        torch_home(root).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BeatThisSetupError(
            "Beat This!用のフォルダを作成できませんでした"
            f"（{type(exc).__name__}）。その間も従来推定で"
            "制作できます") from exc
    commands = install_commands(root, base_python)
    stages = (
        "Beat This!用の隔離環境を作成しています…",
        "CPU版PyTorchをダウンロードしています"
        "（無料・約130MB、初回だけ時間がかかります）…",
        "Beat This!本体をダウンロードしています（無料）…",
    )
    for argv, stage in zip(commands, stages):
        # Reuse an existing venv on retry; recreating it would
        # throw away already-downloaded packages.
        if argv[1:3] == ["-m", "venv"] and venv_python(root).is_file():
            continue
        progress(stage)
        try:
            if runner is not None:
                rc = runner(argv, progress)
            else:
                rc = _run_streaming(argv, progress, timeout=3600)
        except BeatThisSetupError:
            raise
        except Exception as exc:
            raise BeatThisSetupError(
                "Beat This!の導入に失敗しました"
                f"（{stage}／{type(exc).__name__}）。"
                "その間も従来推定で制作できます") from exc
        if rc != 0:
            raise BeatThisSetupError(
                "Beat This!の導入に失敗しました"
                f"（{stage}／終了コード{rc}）。"
                "ネット接続を確認して、もう一度試してください。"
                "その間も従来推定で制作できます")
    progress("Beat This!のモデル（final0・約78MB）を"
             "ダウンロードして動作確認しています…")
    worker = worker or analyze_via_worker
    # ignore_cleanup_errors: on Windows a just-exited worker
    # can still hold click.wav briefly, and a cleanup
    # PermissionError must not fail a completed setup.
    # (The kwarg is Python 3.10+; fall back for older.)
    try:
        tmp_ctx = tempfile.TemporaryDirectory(
            prefix="beat-this-setup-", ignore_cleanup_errors=True)
    except TypeError:
        tmp_ctx = tempfile.TemporaryDirectory(
            prefix="beat-this-setup-")
    with tmp_ctx as tmp:
        wav = _click_track_wav(Path(tmp) / "click.wav")
        try:
            beats, downbeats, payload = worker(
                wav, {"beat_this_checkpoint": CHECKPOINT,
                      "beat_this_device": "cpu"},
                root=root, timeout=1800)
        except BeatThisSetupError:
            raise
        except Exception as exc:
            raise BeatThisSetupError(
                "Beat This!の動作確認に失敗しました"
                f"（{type(exc).__name__}）") from exc
    if not isinstance(beats, (list, tuple)) or len(beats) < 4 \
            or not isinstance(downbeats, (list, tuple)) \
            or not downbeats:
        raise BeatThisSetupError(
            "Beat This!の動作確認でビートを検出できませんでした")
    versions = (payload.get("versions")
                if isinstance(payload, dict) else None)
    marker = {
        "schema": SCHEMA,
        "checkpoint": CHECKPOINT,
        "python": str(venv_python(root)),
        "versions": versions if isinstance(versions, dict)
        else {},
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    tmp_marker = marker_path(root).with_name(
        marker_path(root).name + ".tmp")
    try:
        tmp_marker.write_text(
            json.dumps(marker, ensure_ascii=False, indent=2)
            + "\n", encoding="utf-8")
        tmp_marker.replace(marker_path(root))
    except OSError as exc:
        raise BeatThisSetupError(
            "Beat This!の導入記録を保存できませんでした"
            f"（{type(exc).__name__}）。その間も従来推定で"
            "制作できます") from exc
    progress("音ハメ：Beat This!の導入が完了しました")
    return status(root)


def main(argv=None):
    # pip/progress lines may contain characters a cp932 console
    # cannot encode; replace instead of crashing the launcher.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--status" in argv:
        print(display_text())
        return 0
    if "--setup" in argv:
        if auto_setup_disabled() and "--force" not in argv:
            print("[Beat This!] 自動導入は無効化されています"
                  "（MONTAGE_BEAT_THIS_SETUP=0）。"
                  "従来推定で起動します")
            return 0
        try:
            run_setup(lambda line: print(f"[Beat This!] {line}",
                                         flush=True),
                      force="--force" in argv)
        except BeatThisSetupError as exc:
            # Never block the app: heuristic estimation still works
            # and the GUI button can retry the setup.
            print(f"[Beat This!] {exc}", file=sys.stderr)
            print("[Beat This!] 従来推定で起動します",
                  file=sys.stderr)
            return 1
        return 0
    print("使い方: python -m montage_studio.beat_this_env "
          "--setup [--force] | --status")
    return 2


if __name__ == "__main__":
    sys.exit(main())
