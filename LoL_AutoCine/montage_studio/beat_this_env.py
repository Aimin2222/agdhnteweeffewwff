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
        return Path(root)
    override = os.environ.get("MONTAGE_BEAT_THIS_ENV_DIR", "").strip()
    if override:
        return Path(override)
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
    if not python.is_file():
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
    info["versions"] = data.get("versions") or {}
    info["installed_at"] = data.get("installed_at", "")
    return info


def display_text(state=None, *, last_used=None):
    """Always-visible GUI line: which engine 音ハメ will use."""
    if beat_this_disabled():
        return "音ハメ：従来推定（Beat This!は無効化されています）"
    state = state or status()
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
    base_python = base_python or sys.executable
    python = str(venv_python(root))
    pip = [python, "-m", "pip", "install",
           "--disable-pip-version-check", "--no-input"]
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
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env)
    deadline = time.monotonic() + timeout if timeout else None
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                progress(line)
            if deadline and time.monotonic() > deadline:
                proc.kill()
                raise BeatThisSetupError(
                    f"時間がかかりすぎたため中止しました：{argv[0]}")
        return proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()


def _click_track_wav(path, seconds=8.0, rate=22050):
    """Synthetic 120 BPM click track for the setup self-test."""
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
    config = config or {}
    python = venv_python(root)
    if not python.is_file():
        raise BeatThisSetupError("Beat This!の環境がありません")
    request = {
        "audio_path": str(audio_path),
        "checkpoint": config.get("beat_this_checkpoint", CHECKPOINT),
        "device": config.get("beat_this_device", "cpu"),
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
    payload = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(payload, dict) or not payload.get("ok"):
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("error", ""))[:200]
        raise BeatThisSetupError(
            "Beat This!の解析に失敗しました"
            + (f"（{detail}）" if detail else ""))
    return payload.get("beats"), payload.get("downbeats"), payload


def run_setup(progress=lambda line: None, *, root=None,
              base_python=None, runner=None, worker=None,
              force=False):
    """Install/verify the isolated Beat This! environment.

    Returns the status dict.  Raises BeatThisSetupError with a
    Japanese message on failure; a partial install keeps its venv
    so a retry resumes from pip's cache instead of starting over.
    ``runner``/``worker`` are test seams.
    """
    if beat_this_disabled():
        progress("Beat This!は無効化されているため導入しません")
        return status(root)
    current = status(root)
    if current["state"] == "ready" and not force:
        progress("音ハメ：Beat This!は導入済みです")
        return current
    root_path = env_root(root)
    root_path.mkdir(parents=True, exist_ok=True)
    torch_home(root).mkdir(parents=True, exist_ok=True)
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
        if runner is not None:
            rc = runner(argv, progress)
        else:
            rc = _run_streaming(argv, progress, timeout=3600)
        if rc != 0:
            raise BeatThisSetupError(
                "Beat This!の導入に失敗しました"
                f"（{stage}／終了コード{rc}）。"
                "ネット接続を確認して、もう一度試してください。"
                "その間も従来推定で制作できます")
    progress("Beat This!のモデル（final0・約78MB）を"
             "ダウンロードして動作確認しています…")
    worker = worker or analyze_via_worker
    with tempfile.TemporaryDirectory(prefix="beat-this-setup-") as tmp:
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
    if not beats or len(beats) < 4 or not downbeats:
        raise BeatThisSetupError(
            "Beat This!の動作確認でビートを検出できませんでした")
    marker = {
        "schema": SCHEMA,
        "checkpoint": CHECKPOINT,
        "python": str(venv_python(root)),
        "versions": (payload or {}).get("versions") or {},
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    tmp_marker = marker_path(root).with_suffix(".json.tmp")
    tmp_marker.write_text(
        json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    tmp_marker.replace(marker_path(root))
    progress("音ハメ：Beat This!の導入が完了しました")
    return status(root)


def main(argv=None):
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
