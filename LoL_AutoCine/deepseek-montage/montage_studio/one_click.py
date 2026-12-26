"""One-click montage pipeline (fix91: 再監査・実機堅牢化)."""
from __future__ import annotations

import bisect
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    from . import killscene as _killscene
except ImportError:  # direct script execution / partial vendoring
    import killscene as _killscene

try:
    from .constants import (
        BLOOM_RENDER_CAP, CINEMA_BAR_DEFAULT, CINEMA_BAR_MAX,
        CONTRAST_RANGE, FLASH_RENDER_CAP, KILL_FLASH_DEFAULT,
        PUSH_DEFAULT_DURATION_S, PUSH_DURATION_RANGE,
        PUSH_RATE_RANGE, SATURATION_BASE_RANGE, SHAKE_CAP,
        SHOT_DURATION_MIN_S, SPEED_SLOW_RANGE,
        VALID_TRANSITION_MASKS, XFADE_DURATION,
        XFADE_TRANSITIONS)
except ImportError:  # direct script execution
    from constants import (  # noqa: F401
        BLOOM_RENDER_CAP, CINEMA_BAR_DEFAULT, CINEMA_BAR_MAX,
        CONTRAST_RANGE, FLASH_RENDER_CAP, KILL_FLASH_DEFAULT,
        PUSH_DEFAULT_DURATION_S, PUSH_DURATION_RANGE,
        PUSH_RATE_RANGE, SATURATION_BASE_RANGE, SHAKE_CAP,
        SHOT_DURATION_MIN_S, SPEED_SLOW_RANGE,
        VALID_TRANSITION_MASKS, XFADE_DURATION,
        XFADE_TRANSITIONS)



class _MasterAlreadyApplied(Exception):
    """fix99 control flow: AI master already directed."""


def _ensure_utf8_stdio():
    # Windows(cp932)でも ² や絵文字の print で落ちないようにする。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_stdio()

# --- 堅牢化ヘルパー (fix90: 実機で落ちないための入力正規化) ---
# 正常入力では従来と同一の値を返す。壊れた入力だけ既定値/クランプに倒す。

def _safe_float(value, default=None):
    """None/文字列/NaN/inf/bool を安全に float 化する。失敗時は default。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(str(value).strip()) if isinstance(value, str) \
            else float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if math.isfinite(out) else default


def _safe_int(value, default=None):
    out = _safe_float(value)
    return default if out is None else int(out)


def _clamp(value, lo, hi, default):
    out = _safe_float(value, default)
    return max(lo, min(hi, out))


def _float_list(value, sort=False):
    """list/tuple の中から有限な数値だけを float で取り出す。"""
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for item in value:
        f = _safe_float(item)
        if f is not None:
            out.append(f)
    return sorted(out) if sort else out


def _safe_bool(value, default):
    """設定の真偽値を正規化する。"false" 文字列が真になる事故防止。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value) if math.isfinite(value) else default
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "yes", "on", "1"):
            return True
        if v in ("false", "no", "off", "0", ""):
            return False
    return default


def _is_same_path(a, b):
    try:
        return os.path.normcase(os.path.abspath(str(a))) == \
            os.path.normcase(os.path.abspath(str(b)))
    except (OSError, ValueError):
        return False


@contextlib.contextmanager
def _fc_args(fc):
    """filter_complex 引数を返す。長大な場合は script ファイル経由。

    Windows のコマンドライン長制限 (約32k) で多クリップ結合が
    CreateProcess エラーになるのを防ぐ。通常長では従来どおり。
    """
    # fix140: explicit filter threads (0=auto/cores;
    # MONTAGE_FC_THREADS overrides).  Python never touches
    # frames directly (no numpy/cv2/PIL in render path);
    # ffmpeg subprocess + Ollama + filming dominate, so
    # Rust/C rewrite would save ~3% (DeepSeek+Muse).
    _fct = os.environ.get("MONTAGE_FC_THREADS", "0")
    if len(fc) <= 6000:
        yield ["-filter_complex_threads", _fct,
               "-filter_complex", fc]
        return
    fd, name = tempfile.mkstemp(prefix="montage-fc-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(fc)
        yield ["-filter_complex_threads", _fct,
               "-filter_complex_script", name]
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def _env_int(name, default):
    # 環境変数が壊れていても import 自体が落ちないようにする。
    out = _safe_int(os.environ.get(name))
    return default if out is None else out


def _safe_print(*args, **kwargs):
    # pythonw (stdout=None) や閉じたパイプでも落ちない print。
    try:
        print(*args, **kwargs)
    except Exception:
        pass


_EXCEPT_LOG_SEEN = set()


def _except_log(tag, exc, progress=None, once=False):
    """cleanup-C: a swallowed failure that can change the
    finished video / AI material / re-ask cost is named,
    never silent.  Fallback behaviour is unchanged; only
    the cause becomes visible.  once=True for hot
    measurement helpers (one broken tool = one line)."""
    if once:
        if tag in _EXCEPT_LOG_SEEN:
            return
        _EXCEPT_LOG_SEEN.add(tag)
    msg = (f"  [EXCEPT-LOG] {tag}: "
           f"{type(exc).__name__}: {exc}")
    if callable(progress):
        try:
            progress(msg)
            return
        except Exception:
            pass
    _safe_print(msg, flush=True)


def _wrap_progress(progress):
    """progress コールバックの例外で本処理を落とさないラッパー。"""
    if progress is None or not callable(progress):
        return lambda msg: _safe_print(f"[montage] {msg}", flush=True)

    def _cb(msg):
        try:
            progress(msg)
        except Exception:
            pass
    return _cb


_FFMPEG_TIMEOUT = 1800  # 1回のffmpeg実行の上限(秒)。通常は数分以内。


def _run(cmd, timeout=_FFMPEG_TIMEOUT):
    """ffmpeg等を実行。失敗時は stderr 末尾付き RuntimeError。

    ffmpeg/ffprobe 欠如 (FileNotFoundError) やハング (timeout) も
    分かりやすい例外に変換する。stderr は bytes のまま受けて
    utf-8/replace で読むので cp932 環境でもデコードで落ちない。
    """
    cmd = [str(c) for c in cmd]
    if not cmd:
        raise RuntimeError("実行コマンドが空です。")
    if any("\x00" in c for c in cmd):
        raise RuntimeError(
            f"{cmd[0]} の引数に NUL 文字が含まれています。")
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(
            f"{cmd[0]} が見つかりません。ffmpeg/ffprobe を"
            f"インストールして PATH を通してください。") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"{cmd[0]} が {timeout}秒でタイムアウトしました。") from None
    except OSError as exc:
        raise RuntimeError(f"{cmd[0]} の実行に失敗: {exc}") from None
    if proc.returncode != 0:
        tail = (proc.stderr or b"").decode(
            "utf-8", errors="replace").strip().splitlines()
        # fix144: frame=0 xfade failures were undiagnosable
        # from the last 3 stderr lines.  Log the full command
        # (filter_complex included) and the stderr tail.
        _safe_print("  [FFMPEG-FAIL] cmd=" + " ".join(cmd))
        for _ln in tail[-40:]:
            _safe_print(f"  [FFMPEG-FAIL] {_ln}")
        detail = " / ".join(tail[-3:]) if tail else "(stderrなし)"
        raise RuntimeError(
            f"{cmd[0]} が終了コード {proc.returncode} で失敗: "
            f"{detail[:500]}")
    return proc


# fix156: GPU shot-path crash circuit breaker.  montage_34:
# 12/14 shot renders burned 4 doomed GPU attempts each
# (exit 3221225477 access violation) before the CPU-safe
# chain succeeded.  First such crash on the GPU shot path
# disables GPU shot attempts for the rest of the run; shots
# go straight to the same CPU-safe chain that succeeded.
# Reset per generation in one_click_pipeline (covers
# prerenders, both versions and critic rounds).
_GPU_SHOT_CRASH = threading.Event()
_GPU_SHOT_CRASH_LOCK = threading.Lock()
_ACCESS_VIOLATION_CODES = ("3221225477", "-1073741819")


def _is_access_violation(exc):
    text = str(exc or "")
    return any(code in text for code in _ACCESS_VIOLATION_CODES)


def _gpu_shot_circuit_tripped():
    return _GPU_SHOT_CRASH.is_set()


def _trip_gpu_shot_circuit(reason=""):
    with _GPU_SHOT_CRASH_LOCK:
        first = not _GPU_SHOT_CRASH.is_set()
        _GPU_SHOT_CRASH.set()
    if first:
        _safe_print(
            "  [RENDER-CIRCUIT] GPU shot path access "
            f"violation ({str(reason)[:120]}); GPU shot "
            "attempts disabled for this run, CPU-safe direct")
        _degraded222(
            "gpu_circuit_tripped_cpu_safe",
            "GPU shot path access violation; remaining "
            f"shots cpu-safe: {str(reason)[:160]}")
    return first


def _reset_gpu_shot_circuit():
    with _GPU_SHOT_CRASH_LOCK:
        _GPU_SHOT_CRASH.clear()


class _PrerenderGate:
    """fix156: prerender concurrency gate.

    Executor has 4 workers, but only 2 renders run while
    filming (fix150: parallel prerenders slowed lossless
    filming into timeouts).  open() after filming releases
    2 more permits so the backlog drains with 4 workers
    instead of blocking render_final_mp4 on 2.
    """

    def __init__(self, filming_workers=2, drain_workers=4):
        self._sem = threading.Semaphore(max(1, filming_workers))
        self._extra = max(0, drain_workers - filming_workers)
        self._opened = False
        self._lock = threading.Lock()

    def open(self):
        with self._lock:
            if self._opened:
                return False
            self._opened = True
        for _ in range(self._extra):
            self._sem.release()
        return True

    def run(self, fn, *args, **kwargs):
        with self._sem:
            return fn(*args, **kwargs)


def _pair(value, default):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        a = _safe_float(value[0], default[0])
        b = _safe_float(value[1], default[1])
        return (a, b)
    return tuple(default)


_X264_PRESETS = {
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow", "placebo"}


def _sanitize_cfg(cfg):
    """設定を既定値とマージし、型・範囲を正規化した dict を返す。

    正常な設定では値がそのまま保たれる。未知のキーは保持する。
    """
    out = dict(DEFAULT_CONFIG)
    if isinstance(cfg, dict):
        out.update(cfg)
    d = DEFAULT_CONFIG
    # 解像度: yuv420p は偶数必須。奇数/不正は偶数化/既定値。
    res = _pair(out.get("resolution"), d["resolution"])
    # 巨大解像度は x264/メモリで即死するので 8K を上限にする
    w = max(16, min(7680, int(res[0]) // 2 * 2))
    h = max(16, min(4320, int(res[1]) // 2 * 2))
    out["resolution"] = (w, h)
    out["fps"] = int(_clamp(out.get("fps"), 1, 240, d["fps"]))
    lo, hi = _pair(out.get("target_duration_seconds"),
                   d["target_duration_seconds"])
    lo, hi = max(0.5, min(3600.0, lo)), max(0.5, min(3600.0, hi))
    if hi < lo:
        lo, hi = hi, lo
    out["target_duration_seconds"] = (lo, hi)
    c0, c1 = _pair(out.get("climax_position"), d["climax_position"])
    c0, c1 = _clamp(c0, 0.0, 1.0, 0.7), _clamp(c1, 0.0, 1.0, 0.95)
    out["climax_position"] = (min(c0, c1), max(c0, c1))
    for key, lo_v, hi_v in (
            # Aimin rule: always show the 4s before the kill.
            ("pre_kill_seconds", 4.0, 60.0),
            ("post_kill_seconds", 0.0, 30.0),
            ("min_shot_seconds", 0.1, 60.0),
            ("pre_roll_freeze_max", 0.0, 60.0),
            ("cinema_bar_fraction", 0.0, 0.45),
            ("punch_normal", 0.0, 1.0),
            ("punch_finale", 0.0, 1.0),
            ("skillshot_saturation", 0.0, 3.0),
            ("skillshot_contrast", 0.0, 3.0),
            ("beat_snap_tolerance", 0.0, 2.0),
            # fix210: game audio never amplified (unity cap,
            # attenuation only); fades forced 0 below.
            ("game_audio_buildup_vol", 0.0, 1.0),
            ("game_audio_kill_vol", 0.0, 1.0),
            ("game_audio_normal_vol", 0.0, 1.0),
            ("game_volume", 0.0, 1.0),
            ("bgm_volume", 0.0, 4.0),
            ("bloom_sigma", 0.0, 200.0),
            ("bloom_opacity", 0.0, 1.0),
            ("shake_amplitude", 0.0, 200.0),
            ("shake_frequency", 0.0, 1000.0),
            ("kill_flash_brightness", -1.0, 1.0),
            ("skillshot_overlay_alpha", 0.0, 1.0)):
        out[key] = _clamp(out.get(key), lo_v, hi_v, d[key])
    out["punch_half_frames"] = int(_clamp(
        out.get("punch_half_frames"), 1, 600, d["punch_half_frames"]))
    # fix102: CA fringe abolished (purple cast); force 0 like grain
    # fix210: audio/video head-tail fades prohibited (Aimin);
    # forced 0 like grain so old settings cannot resurrect them.
    out["fade_in_seconds"] = 0.0
    out["fade_out_seconds"] = 0.0
    out["ai_sfx_ducking"] = "none"
    out["kill_ca_shift"] = 0
    # Film grain is abolished.  Keep the key for old settings files but
    # force it to zero so it can never resurrect.
    out["film_grain"] = 0
    # zoompan の z は 1..10。範囲外/負値は演出が壊れるのでクランプ
    for _zk in ("zoom_into_kill", "zoom_finale"):
        _za, _zb = _pair(out.get(_zk), d[_zk])
        out[_zk] = (_clamp(_za, 1.0, 5.0, d[_zk][0]),
                    _clamp(_zb, 1.0, 5.0, d[_zk][1]))
    _ca0, _ca1 = _pair(out.get("skillshot_ca_window"),
                        d["skillshot_ca_window"])
    out["skillshot_ca_window"] = (
        _clamp(_ca0, 0.0, 5.0, d["skillshot_ca_window"][0]),
        _clamp(_ca1, 0.0, 5.0, d["skillshot_ca_window"][1]))
    out["crf"] = int(_clamp(out.get("crf"), 0, 51, d["crf"]))
    if not isinstance(out.get("preset"), str) \
            or out.get("preset") not in _X264_PRESETS:
        out["preset"] = d["preset"]
    out["parallel_workers"] = int(_clamp(
        out.get("parallel_workers"), 1, 16, d["parallel_workers"]))
    # fix225: critic is one round only (Aimin decision);
    # old settings cannot resurrect a second round.
    out["critic_max_rounds"] = int(_clamp(
        out.get("critic_max_rounds"), 0, 1, d["critic_max_rounds"]))
    out["vlm_timeout"] = int(_clamp(
        out.get("vlm_timeout"), 1, 3600, d["vlm_timeout"]))
    out["ref_frames_per_shot"] = int(_clamp(
        out.get("ref_frames_per_shot"), 0, 30,
        d["ref_frames_per_shot"]))
    if not isinstance(out.get("lut_dir"), (str, os.PathLike)) \
            or not str(out.get("lut_dir")) \
            or "\x00" in str(out.get("lut_dir")):
        out["lut_dir"] = d["lut_dir"]
    luts = out.get("luts")
    out["luts"] = (
        {k: v for k, v in luts.items()
         if isinstance(k, str)
         and isinstance(v, (str, os.PathLike))
         and "\x00" not in str(v)}
        if isinstance(luts, dict) else dict(d["luts"]))
    colors = out.get("skillshot_colors")
    out["skillshot_colors"] = (
        {k: v for k, v in colors.items() if isinstance(v, str)}
        if isinstance(colors, dict) else dict(d["skillshot_colors"]))
    # vignette はフィルタ文字列に直接入るため書式を限定する
    # (不正値/フィルタ注入で全ショットが落ちるのを防ぐ)
    _vig = out.get("vignette")
    if _vig is not None and _vig != "" and not (
            isinstance(_vig, str) and re.fullmatch(
                r"(PI(/\d+(\.\d+)?)?|\d+(\.\d+)?)", _vig.strip())):
        out["vignette"] = d["vignette"]
    elif isinstance(_vig, str):
        out["vignette"] = _vig.strip() or None
    for key in ("ai_director", "ai_required", "replayonly_mode",
                "bloom_enabled", "zoom_breath_enabled",
                "critic_enabled", "use_janetto_refs",
                "critic_abort_on_timeout",
                "effect_peak_enabled"):
        out[key] = _safe_bool(out.get(key), d[key])
    for key in ("vlm_model", "vlm_url"):
        _v = out.get(key)
        if not isinstance(_v, str) or not _v.strip() \
                or "\x00" in _v:
            out[key] = d[key]
    _tp = out.get("target_player")
    out["target_player"] = (
        _tp.strip()[:128]
        if isinstance(_tp, str) and _tp.strip()
        and "\x00" not in _tp else None)
    return out


def _escape_filter_path(path):
    """ffmpeg フィルタ内パス用エスケープ (Windows のドライブ文字対策)。"""
    p = str(path).replace("\\", "/")
    return "'" + p.replace("'", "\\'").replace(":", "\\:") + "'"


def _escape_drawtext(text):
    """drawtext の text='...' 内で壊れる文字を無害化する。"""
    # NUL/制御文字/孤立サロゲートは subprocess 引数で即例外になる
    t = str(text).encode("utf-8", errors="replace").decode(
        "utf-8", errors="replace")
    t = "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F
                else " " for ch in t)[:48]
    # \' は後続の enable='...' の解析を壊す ffmpeg の癖があるため
    # 見た目がほぼ同じ ’ に置き換える。
    t = t.replace("'", "\u2019")
    t = t.replace("\\", "\\\\")
    t = t.replace(":", "\\:")
    return t


_FONT_CACHE = []


def _drawtext_font_arg():
    """使えるフォントがあれば fontfile 指定を返す。

    Windows の ffmpeg はフォント未指定だと drawtext が失敗する
    ことがあるため、標準フォントを探して明示する。無ければ空。
    """
    if _FONT_CACHE:
        return _FONT_CACHE[0]
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\YuGothB.ttc",
        r"C:\Windows\Fonts\meiryob.ttc",
        r"C:\Windows\Fonts\msgothic.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    arg = ""
    for cand in candidates:
        try:
            if Path(cand).is_file():
                arg = f":fontfile={_escape_filter_path(cand)}"
                break
        except OSError:
            continue
    _FONT_CACHE.append(arg)
    return arg


def _resolve_ffmpeg():
    # fix116: system ffmpeg 9.1 needs NVENC API 13.1 / driver
    # >=610; PC driver 582.78 (API 13.0) cannot NVENC with it.
    # Prefer an NVENC-capable ffmpeg 8.1 install when present
    # (measured working on the PC); env override wins.
    import os as _os
    env = _os.environ.get("MONTAGE_FFMPEG")
    if env:
        return env
    for cand in (
        r"C:\ffmpeg81\ffmpeg-n8.1-latest-win64-gpl-8.1\bin"
        r"\ffmpeg.exe",
        r"C:\ffmpeg81\bin\ffmpeg.exe",
    ):
        if _os.path.isfile(cand):
            return cand
    return "ffmpeg"


FFMPEG = _resolve_ffmpeg()
FFPROBE = (FFMPEG[:-len("ffmpeg.exe")] + "ffprobe.exe"
           if FFMPEG.lower().endswith("ffmpeg.exe")
           else "ffprobe")
FPS = 60

# XFADE_DURATION: constants.py (single source).
KILL_FLASH_SECONDS = 0.16
SKILLSHOT_ZOOM_BOOST = 1.40
PARALLEL_WORKERS = 4

DEFAULT_CONFIG = {
    "resolution": (1920, 1080),
    "fps": FPS,
    "target_duration_seconds": (25.0, 50.0),  # fix111: room for more kills
    "climax_position": (0.70, 0.95),
    "pre_kill_seconds": 4.0,
    "post_kill_seconds": 1.2,
    "min_shot_seconds": 1.6,
    "pre_roll_freeze_max": 5.0,
    "cinema_bar_fraction": CINEMA_BAR_DEFAULT,  # 65px@1080
    "vignette": None,
    "film_grain": 0,
    "zoom_into_kill": (1.00, 1.07),
    "zoom_finale": (1.00, 1.10),
    "punch_normal": 0.10,
    "punch_finale": 0.14,
    "punch_half_frames": 12,
    "kill_ca_shift": 0,  # fix101: CA fringe read as purple; janetto uses none
    "skillshot_saturation": 1.30,
    "skillshot_contrast": 1.12,
    "skillshot_ca_window": (0.15, 0.20),
    "fade_in_seconds": 0.0,  # fix210: fades prohibited
    "fade_out_seconds": 0.0,
    "lut_dir": "luts",
    "luts": {"warm": "warm.cube",
             "greencut": "greencut.cube",
             "sun": "sun.cube",
             "haze": "haze.cube"},
    # fix110: crf18 through 4+ re-encodes read as bad quality
    # (montage_8).  Final crf14, intermediates crf12.
    "crf": 14,
    "preset": "medium",
    "parallel_workers": PARALLEL_WORKERS,
    "beat_snap_tolerance": 0.30,
    "game_audio_buildup_vol": 0.55,
    "game_audio_kill_vol": 1.0,  # fix210: never amplify game
    "game_audio_normal_vol": 0.75,
    "game_volume": 0.90,
    "bgm_volume": 0.55,
    "ai_director": True,
    # fix210: production entry (one_click_pipeline) forces
    # True unless explicit allow_non_ai_test; direct unit
    # calls keep the explicit cfg value.
    "ai_required": False,
    "replayonly_mode": False,
    "skillshot_colors": {
        "gold": "0xFFD700",
        "violet": "0x9933FF",
        "cyan": "0x00D9FF",
        "orange": "0xFF6600",
        "red": "0xFF3333",
    },
    "bloom_enabled": True,
    "bloom_sigma": 18,
    "bloom_opacity": 0.14,  # fix101: was double bloom (per-shot + final)
    "zoom_breath_enabled": True,
    "shake_amplitude": 10.0,
    "shake_frequency": 55.0,
    "kill_flash_brightness": KILL_FLASH_DEFAULT,  # fix104
    "skillshot_overlay_alpha": 0.22,
    "critic_enabled": True,
    # fix164: effect-peak emphasis (AI-judged).  Env
    # MONTAGE_EFFECT_PEAK=0 disables for A/B.
    "effect_peak_enabled": True,
    "critic_abort_on_timeout": True,
    # fix96: 主人公キャラ指定 (10人から選択)。None=全員のキル。
    "target_player": None,
    "recording_dir": None,
    "replay_film": True,
    "critic_max_rounds": 1,
    "vlm_model": os.environ.get(
        "MONTAGE_VLM_MODEL", "qwen3-vl-janetto-v3:latest"),
    "vlm_url": os.environ.get(
        "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434"),
    # fix96: 30秒では足りず既定60秒 (暖機時実測21秒)。
    # 実効timeoutはcritic側で更に引き上げられる (割れ項目)。
    "vlm_timeout": _env_int("MONTAGE_VLM_TIMEOUT", 60),
    "use_janetto_refs": True,
    "ref_frames_per_shot": 1,  # fix102c: 3 refs -> VLM empty
}


def _configured_ai_model():
    """Actual director model name (env override respected, new default)."""
    try:
        from .ai_director import AI_MODEL as _m
    except Exception as _exc:
        _except_log("configured_ai_model_import", _exc,
                    once=True)
        _m = ""
    return (str(_m or "").strip()
            or os.environ.get("MONTAGE_AI_MODEL", "").strip()
            or "qwen3-janetto-text-v2:latest")


def _duration_steps(lo, hi):
    lo = _safe_float(lo, 0.5)
    hi = _safe_float(hi, lo)
    if hi < lo:
        lo, hi = hi, lo
    lo = max(0.5, lo)
    hi = min(max(lo, hi), lo + 3600.0)  # 暴走防止の上限
    # 候補数が爆発しないよう、広い範囲では刻みを粗くする
    step = 0.5 if hi - lo <= 60.0 else max(0.5, (hi - lo) / 240.0)
    out, d = [], lo
    while d <= hi + 1e-6 and len(out) < 1000:
        out.append(round(d, 2))
        d += step
    return out or [round(lo, 2)]


def select_music_segment(analysis, duration_range, climax_position):
    if not isinstance(analysis, dict):
        analysis = {}
    total = _safe_float(analysis.get("duration"), 60.0)
    total = max(0.0, min(total, 4 * 3600.0))
    # 負値/範囲外の beat は開始位置が負になり atrim 等で壊れる
    beats = [b for b in _float_list(analysis.get("beats"), sort=True)
             if 0.0 <= b <= total][:100000]
    downbeats = [b for b in _float_list(
        analysis.get("downbeats"), sort=True)
        if 0.0 <= b <= total][:100000]
    energy = [max(-1e6, min(1e6, v)) for v in
              _float_list(analysis.get("energy_curve"))]
    if total > 0:
        energy = energy[:max(1, int(total * 2) + 1)]
    bpm = _safe_float(analysis.get("bpm"))
    if bpm is not None:
        bpm = round(_clamp(bpm, 20.0, 400.0, 120.0), 1)
    duration_range = _pair(
        duration_range, DEFAULT_CONFIG["target_duration_seconds"])
    climax_position = _pair(
        climax_position, DEFAULT_CONFIG["climax_position"])
    if not energy:
        energy = [0.5] * max(1, int(total * 2))
    climax_idx = max(range(len(energy)), key=lambda i: energy[i])
    climax_t = climax_idx * 0.5
    lo, hi = duration_range
    lo, hi = max(0.5, lo), max(0.5, hi)
    if hi < lo:
        lo, hi = hi, lo
    climax_position = (
        _clamp(climax_position[0], 0.0, 1.0, 0.7),
        _clamp(climax_position[1], 0.0, 1.0, 0.95))
    rel_lo = min(climax_position[0], 0.50)
    rel_hi = max(climax_position[1], 1.00)
    starts = downbeats or beats or [0.0]
    candidates = []
    for s in starts:
        for dur in _duration_steps(lo, hi):
            e = s + dur
            if e > total:
                continue
            rel = (climax_t - s) / dur
            if not (rel_lo <= rel <= rel_hi):
                continue
            _bi = bisect.bisect_left(beats, s)
            _bj = bisect.bisect_right(beats, e)
            beats_in = [b - s for b in beats[_bi:_bj]]
            if len(beats_in) < 4:
                continue
            density = len(beats_in) / dur
            align = 1.0 - abs(rel - sum(climax_position) / 2)
            seg_e = energy[int(s * 2):int(e * 2)]
            if not seg_e:
                continue
            contrast = max(seg_e) - min(seg_e)
            score = density + 1.5 * align + 0.5 * contrast
            candidates.append({
                "start": round(s, 3), "end": round(e, 3),
                "duration": round(dur, 3), "bpm": bpm,
                "beats_in": [round(b, 3) for b in beats_in],
                "downbeats_in": [
                    round(d - s, 3) for d in downbeats[
                        bisect.bisect_left(downbeats, s):
                        bisect.bisect_right(downbeats, e)]],
                "climax_t": round(climax_t - s, 3),
                "climax_rel": round(rel, 3),
                "energy_curve": seg_e,
                "score": round(score, 3),
                "candidate_count": 0,
                "selection_reason": "matched"})
    if candidates:
        candidates.sort(key=lambda c: -c["score"])
        best = candidates[0]
        best["candidate_count"] = len(candidates)
        return best
    dur = max(0.1, min(total, hi)) if total > 0 else 0.1
    reasons = []
    if total < lo:
        reasons.append(f"source_short({total:.1f}s<{lo:.1f}s)")
    if len(beats) < 4:
        reasons.append(f"few_beats({len(beats)})")
    if not reasons:
        reasons.append("no_position_match")
    return {
        "start": 0.0, "end": round(dur, 3),
        "duration": round(dur, 3), "bpm": bpm,
        "beats_in": [round(b, 3) for b in
                     beats[:bisect.bisect_right(beats, dur)]],
        "downbeats_in": [round(d, 3) for d in
                         downbeats[:bisect.bisect_right(
                             downbeats, dur)]],
        "climax_t": round(climax_t, 3),
        "climax_rel": round(climax_t / max(dur, 1e-6), 3),
        "energy_curve": energy[:int(dur * 2)],
        "score": 0.0,
        "candidate_count": 0,
        "selection_reason": ";".join(reasons),
    }


def _finalize_extraction_events(kills, skill_times, objectives):
    """正規化済みキル/スキル時刻/目的物から抽出イベント列を作る。"""
    events = []
    kill_times = []
    for k in kills or []:
        if not isinstance(k, dict):
            continue
        ts = _safe_float(k.get("time"))
        if ts is None or ts < 0 or ts > 86400.0:
            continue
        assists = k.get("assists")
        if not isinstance(assists, (list, tuple)):
            assists = k.get("assisters")
        if not isinstance(assists, (list, tuple)):
            assists = []
        killer = k.get("killer")
        victim = k.get("victim")
        events.append({
            "time": round(ts, 3), "type": "kill",
            "killer": killer,
            "victim": victim,
            "assists": list(assists),
            "position": k.get("position"),
            "event_id": k.get("event_id"),
            "multi_kill_count": 1, "skillshot": False})
        kill_times.append(ts)
    skill_times = sorted(
        t for t in (_safe_float(x) for x in (skill_times or []))
        if t is not None and 0 <= t <= 86400.0)
    for obj in objectives or []:
        if not isinstance(obj, dict):
            continue
        ts = _safe_float(obj.get("time"))
        if ts is None or ts < 0 or ts > 86400.0:
            continue
        events.append({"time": round(ts, 3), "type": "objective",
                       "position": obj.get("position")})
    by_time = sorted(kill_times)
    for e in events:
        if e["type"] != "kill":
            continue
        lo = bisect.bisect_left(by_time, e["time"] - 10.0)
        hi = bisect.bisect_right(by_time, e["time"] + 10.0)
        e["multi_kill_count"] = max(1, hi - lo)
        slo = bisect.bisect_left(skill_times, e["time"] - 2.5)
        shi = bisect.bisect_right(skill_times, e["time"])
        e["skillshot"] = shi > slo
    events.sort(key=lambda e: e["time"])
    return events


def _events_from_timeline(timeline_json):
    if not isinstance(timeline_json, dict) or not timeline_json:
        return []
    raw = timeline_json.get("frames") or timeline_json.get("events") or []
    if isinstance(raw, dict):
        raw = [raw]
    elif not isinstance(raw, (list, tuple)):
        return []
    # fix95: timebase pre-scan (DeepSeek web骨子).  match-v5 timeline
    # timestamps are ms; EventTime is seconds.  Old per-event
    # `ts > 86400` misread ms kills before 86.4s of game time.
    _all_ts = []
    for _item in raw:
        _evs = (_item.get("events")
                if isinstance(_item, dict) and "events" in _item
                else [_item])
        if isinstance(_evs, dict):
            _evs = [_evs]
        for _e in _evs if isinstance(_evs, (list, tuple)) else []:
            if isinstance(_e, dict):
                _v = _safe_float(_e.get("timestamp")
                                 if _e.get("timestamp") is not None
                                 else _e.get("time"))
                if _v is not None:
                    _all_ts.append(_v)
    _divisor = 1000.0 if _all_ts and max(_all_ts) > 3600.0 else 1.0
    kills, skill_times, objectives = [], [], []
    for item in raw:
        evs = (item.get("events")
               if isinstance(item, dict) and "events" in item
               else [item])
        if isinstance(evs, dict):
            evs = [evs]
        elif not isinstance(evs, (list, tuple)):
            continue
        for e in evs:
            if not isinstance(e, dict):
                continue
            payload = e.get("payload")
            if not isinstance(payload, dict):
                payload = e
            ts = e.get("timestamp")
            if ts is None:
                ts = e.get("time")
            if ts is None:
                ts = e.get("EventTime")
            if ts is None:
                ts = payload.get("gameTime")
            ts = _safe_float(ts)
            if ts is None or ts < 0:
                continue
            # EventTime (seconds) is never divided; timestamp/time use
            # the pre-scanned divisor.
            if e.get("EventTime") is None:
                ts = ts / _divisor
            if ts > 86400.0:
                continue  # 単位誤認/壊れた時刻は捨てる
            kind = str(e.get("type") or e.get("EventName")
                       or "").upper()
            if kind in ("CHAMPIONKILL", "CHAMPION_KILL"):
                assists = payload.get("assistingParticipantIds")
                if not isinstance(assists, (list, tuple)):
                    assists = payload.get("assists")
                if not isinstance(assists, (list, tuple)):
                    assists = payload.get("Assisters")
                if not isinstance(assists, (list, tuple)):
                    assists = []
                kills.append({
                    "time": ts,
                    "killer": (payload.get("killerId")
                               or payload.get("killer")
                               or payload.get("KillerName")),
                    "victim": (payload.get("victimId")
                               or payload.get("victim")
                               or payload.get("VictimName")),
                    "assists": assists,
                    "position": payload.get("position"),
                })
            elif "SKILL_LEVEL_UP" in kind or "ABILITY" in kind:
                skill_times.append(ts)
            elif "ELITE_MONSTER" in kind or kind in (
                    "DRAGON", "BARON", "OBJECTIVE"):
                objectives.append({"time": ts,
                                   "position": payload.get("position")})
    return _finalize_extraction_events(kills, skill_times, objectives)


def extract_replay_events(replay_path=None, timeline_json=None,
                          diagnostics=None, progress=None, log=None):
    """リプレイからキル等の抽出イベント列を返す。

    取得経路は montage_studio.replay_events を参照。取れなかった場合は
    diagnostics に source/reason/warnings/attempts を入れる。
    """
    if timeline_json is not None:
        return _events_from_timeline(timeline_json)
    if not replay_path:
        if isinstance(diagnostics, dict):
            diagnostics.clear()
            diagnostics.update({
                "source": None,
                "reason": "リプレイファイルが指定されていません",
                "warnings": [], "attempts": [], "length": None,
                "complete": False})
        return []
    try:
        try:
            from . import replay_events as _re
        except Exception:
            from montage_studio import replay_events as _re
    except Exception as exc:
        if isinstance(diagnostics, dict):
            diagnostics.clear()
            diagnostics.update({
                "source": None,
                "reason": f"リプレイ取得モジュールを読み込めません: {exc}",
                "warnings": [], "attempts": [], "length": None,
                "complete": False})
        return []
    try:
        res = _re.collect_replay_events(
            replay_path, progress=progress, log=log)
    except Exception as exc:
        if isinstance(diagnostics, dict):
            diagnostics.clear()
            diagnostics.update({
                "source": None,
                "reason": ("リプレイイベント取得中に例外が発生しました: "
                           f"{type(exc).__name__}: {exc}"),
                "warnings": [], "attempts": [], "length": None,
                "complete": False})
        return []
    if not isinstance(res, dict):
        if isinstance(diagnostics, dict):
            diagnostics.clear()
            diagnostics.update({
                "source": None,
                "reason": "リプレイイベント取得結果の形式が不正です",
                "warnings": [], "attempts": [], "length": None,
                "complete": False})
        return []
    kills = res.get("kills")
    if not isinstance(kills, list):
        kills = []
    skills = res.get("skills")
    if not isinstance(skills, list):
        skills = []
    objectives = res.get("objectives")
    if not isinstance(objectives, list):
        objectives = []
    if isinstance(diagnostics, dict):
        diagnostics.clear()
        diagnostics.update({
            "source": res.get("source"),
            "reason": res.get("reason"),
            "warnings": list(res.get("warnings") or []),
            "attempts": list(res.get("attempts") or []),
            "length": res.get("length"),
            "complete": bool(res.get("complete")),
            "kills": len(kills),
        })
    return _finalize_extraction_events(kills, skills, objectives)


def _parse_replay(replay_path):
    """互換用: 取得結果を timeline 風の dict にする (失敗時は {})。"""
    try:
        try:
            from . import replay_events as _re
        except Exception:
            from montage_studio import replay_events as _re
        res = _re.collect_replay_events(replay_path)
    except Exception as _exc:
        _except_log("parse_replay_failed", _exc)
        return {}
    if not isinstance(res, dict):
        return {}
    out = []
    for k in res.get("kills") or []:
        if not isinstance(k, dict):
            continue
        out.append({"EventName": "ChampionKill",
                    "EventID": k.get("event_id"),
                    "EventTime": k.get("time"),
                    "KillerName": k.get("killer"),
                    "VictimName": k.get("victim"),
                    "Assisters": k.get("assisters") or [],
                    "position": k.get("position")})
    for t in res.get("skills") or []:
        out.append({"EventName": "SKILL_LEVEL_UP", "EventTime": t})
    if not out:
        return {}
    return {"events": out, "source": res.get("source")}


def _snap(t, grid, tol):
    t = _safe_float(t, 0.0)
    grid = _float_list(grid)
    tol = _safe_float(tol, 0.0)
    if not grid:
        return t
    near = min(grid, key=lambda g: abs(g - t))
    return near if abs(near - t) <= tol else t


def _snap_duration(dur, beats):
    dur = _safe_float(dur, 0.0)
    beats = _float_list(beats, sort=True)
    if dur <= 0:
        return max(0.1, dur) if dur else 0.1
    if len(beats) < 2:
        return dur
    gaps = [beats[i + 1] - beats[i]
            for i in range(len(beats) - 1)]
    gaps = [g for g in gaps if 0.3 < g < 1.0]
    if not gaps:
        return dur
    period = sorted(gaps)[len(gaps) // 2]
    if period <= 0:
        return dur
    n = max(1, round(dur / period))
    return max(0.1, round(n * period, 3))


def _speed_ramp(dur, kill_rel, is_final, energy_curve=None,
                shot_music_start=0.0, skillshot=False):
    dur = max(0.1, _safe_float(dur, 0.1))
    kill_rel = _clamp(kill_rel, 0.0, dur, dur * 0.6)
    climax_slow = 0.55
    if isinstance(energy_curve, (list, tuple)) and energy_curve:
        start = _safe_float(shot_music_start, 0.0)
        idx = int(max(0.0, start) * 2)
        idx = max(0, min(len(energy_curve) - 1, idx))
        energy = _clamp(energy_curve[idx], 0.0, 1.0, 0.5)
        climax_slow = 0.80 - 0.30 * energy
    # Janetto-scale ramp: never go below 0.50x (0.42x read as a freeze).
    climax_slow = max(SPEED_SLOW_RANGE[0],
                      min(SPEED_SLOW_RANGE[1], climax_slow))
    if skillshot:
        climax_slow = max(0.50, min(climax_slow, 0.55))
    slow_half = 0.45 if not skillshot else 0.55
    slow_start = kill_rel - slow_half
    slow_end = kill_rel + slow_half
    if slow_start < 0.3:
        slow_start = 0.0
    if slow_end > dur - 0.3:
        slow_end = dur
    if slow_end <= slow_start + 0.1:
        return {"segments": [{"start": 0.0, "end": dur, "speed": 1.0}]}
    segments = []
    if slow_start > 0.0:
        # fix104: 1.20/1.35 を窓の大半に掛けると早送りに見える
        # (montage_6 Aimin指摘)。加速は控えめに。
        fast = 1.12 if (is_final or skillshot) else 1.06
        segments.append({
            "start": 0.0, "end": slow_start, "speed": fast})
    segments.append({
        "start": slow_start, "end": slow_end,
        "speed": round(climax_slow, 3)})
    if slow_end < dur:
        segments.append({
            "start": slow_end, "end": dur, "speed": 1.0})
    return {"segments": segments}



def _extend_beat_grid(beats, downbeats, duration):
    """fix113: extrapolate the measured grid to the segment end.

    montage_11: beat_this last beat at 85.4s abs, segment
    32.32-89.62s, so beats_in stopped at 53.12s and the finale
    kill (57.06s) measured 4135ms from the nearest downbeat.
    Extending by the median measured period is program
    arithmetic on measured data, not a creative default.
    """
    beats = list(beats or [])
    downbeats = list(downbeats or [])
    if len(beats) >= 2 and duration > 0:
        gaps = [beats[i + 1] - beats[i]
                for i in range(len(beats) - 1)]
        gaps = [g for g in gaps if 0.15 < g < 2.0]
        if gaps:
            period = sorted(gaps)[len(gaps) // 2]
            # Only bridge a short tail (montage_11: 4.2s).
            # A grid ending far before the segment end is a
            # different problem; do not fabricate beats.
            if duration - beats[-1] > max(4.0, period * 16):
                return beats, downbeats
            t = beats[-1]
            while t + period <= duration + 1e-6:
                t = round(t + period, 3)
                beats.append(t)
            if downbeats:
                d = downbeats[-1]
                step = period * 4
                # align extrapolated downbeats to the beat grid
                while d + step <= duration + 1e-6:
                    d = round(d + step, 3)
                    downbeats.append(d)
    return beats, downbeats


def build_music_segment(analysis, start, duration):
    """Materialise an AI-chosen music segment (fix99).

    The AI chose start/duration; the program only extracts the
    measured beats/energy inside it for beat-synced editing.
    """
    if not isinstance(analysis, dict):
        analysis = {}
    total = max(0.0, min(_safe_float(analysis.get("duration"), 0.0),
                         4 * 3600.0))
    duration = max(0.1, min(_safe_float(duration, 0.1),
                            total if total > 0 else 0.1))
    start = max(0.0, min(_safe_float(start, 0.0),
                         max(0.0, total - duration)))
    end = start + duration
    beats = [b for b in _float_list(analysis.get("beats"), sort=True)
             if 0.0 <= b <= total]
    downbeats = [b for b in _float_list(
        analysis.get("downbeats"), sort=True) if 0.0 <= b <= total]
    energy = [max(-1e6, min(1e6, v)) for v in
              _float_list(analysis.get("energy_curve"))]
    seg_e = energy[int(start * 2):int(end * 2)] or [0.5]
    climax_idx = max(range(len(seg_e)), key=lambda i: seg_e[i])
    bpm = _safe_float(analysis.get("bpm"))
    if bpm is not None:
        bpm = round(_clamp(bpm, 20.0, 400.0, 120.0), 1)
    _beats_in, _down_in = _extend_beat_grid(
        [round(b - start, 3) for b in beats if start <= b <= end],
        [round(d - start, 3) for d in downbeats
         if start <= d <= end],
        duration)
    return {
        "start": round(start, 3), "end": round(end, 3),
        "duration": round(duration, 3), "bpm": bpm,
        "beats_in": _beats_in,
        "downbeats_in": _down_in,
        "climax_t": round(climax_idx * 0.5, 3),
        "climax_rel": round(climax_idx * 0.5 / max(duration, 1e-6), 3),
        "energy_curve": seg_e,
        "score": 0.0, "candidate_count": 0,
        "selection_reason": "ai_master",
    }


def _merge_grouped_shots(shots, music):
    """fix130 battle-unit shots: merge consecutive kills the
    AI grouped (shot_groups) into ONE shot when execution can
    really do it, else connect them cutlessly and say why.

    A true merge needs the grouped kills to be one fight in
    source time: kill times strictly increasing and the last
    kill (plus 0.8s aftermath) inside the summed AI edit
    durations, total <=25s.  The merged shot keeps the
    emphasis representative's shot_id (its direction row
    drives camera/effects), carries every member event and
    kill time, and its output window is the sum of the member
    edit durations so music fill is unchanged.  When merging
    is infeasible (reordered kills, fight longer than the
    allocated edit time), members stay separate shots with
    transition_seconds=0 (hard-cut join, xfade floor 0.01s)
    and group_merge="cutless:<reason>" recorded -- never a
    silent drop of the AI grouping.  Singleton groups (the
    old 1-kill-1-shot shape) pass through untouched."""
    if not isinstance(shots, list) or len(shots) < 2:
        return shots
    out = []
    i = 0
    while i < len(shots):
        shot = shots[i]
        positions = shot.get("group_kill_positions") \
            if isinstance(shot, dict) else None
        if not (isinstance(positions, list)
                and len(positions) > 1
                and shot.get("group_position") == positions[0]):
            out.append(shot)
            i += 1
            continue
        members = shots[i:i + len(positions)]
        if len(members) < len(positions) or any(
                m.get("group_kill_positions") != positions
                for m in members):
            out.append(shot)
            i += 1
            continue
        kill_times = [_safe_float(m.get("kill_time"))
                      for m in members]
        total_dur = sum(
            max(0.0, _safe_float(m.get("output_end"), 0.0)
                - _safe_float(m.get("output_start"), 0.0))
            for m in members)
        start = _safe_float(members[0].get("start"), 0.0)
        reason = None
        if any(t is None for t in kill_times) or any(
                kill_times[j + 1] <= kill_times[j]
                for j in range(len(kill_times) - 1)):
            reason = "kill_times_not_increasing"
        elif total_dur > 25.0:
            reason = f"group_duration>{25.0}s({total_dur:.1f})"
        elif kill_times[-1] + 0.8 > start + total_dur:
            # Shift the window start later to keep 0.8s of
            # aftermath after the last kill, as long as the
            # first kill keeps >=2.0s of lead-in.
            _shifted = kill_times[-1] + 0.8 - total_dur
            if _shifted <= kill_times[0] - 2.0:
                start = round(_shifted, 3)
            else:
                reason = (
                    "last_kill_outside_allocated_edit_time"
                    f"(kill@{kill_times[-1]:.1f}+0.8>"
                    f"{start + total_dur:.1f})")
        if reason:
            for j, m in enumerate(members):
                m["group_merge"] = f"cutless:{reason}"
                m["group_kill_times"] = kill_times
                if j > 0:
                    m["group_internal_boundary"] = True
                    m["ai_transition_seconds"] = 0.0
                out.append(m)
            _safe_print(
                f"  [COMPOSITION] group {positions} cutless "
                f"join ({reason}); transition_seconds=0")
            i += len(members)
            continue
        emph_positions = shot.get(
            "group_emphasis_positions") or [positions[-1]]
        emph_members = [members[positions.index(p)]
                        for p in emph_positions
                        if p in positions] or [members[-1]]
        rep = emph_members[0]
        merged = dict(rep)
        merged["events"] = [ev for m in members
                            for ev in (m.get("events") or [])]
        merged["start"] = start
        merged["end"] = round(start + total_dur, 3)
        merged["anchor_time"] = rep["kill_time"]
        merged["kill_time"] = rep["kill_time"]
        merged["group_kill_times"] = kill_times
        merged["group_emphasis_kill_times"] = [
            m["kill_time"] for m in emph_members]
        merged["group_member_shot_ids"] = [
            m.get("shot_id") for m in members]
        merged["group_merge"] = "merged"
        merged["output_start"] = members[0]["output_start"]
        merged["output_end"] = members[-1]["output_end"]
        merged["pre_kill_seconds"] = round(
            rep["kill_time"] - start, 3)
        merged["is_finale"] = any(
            m.get("is_finale") for m in members)
        merged["skillshot"] = any(
            m.get("skillshot") for m in emph_members)
        merged["multi_kill_count"] = max(
            [_safe_int(m.get("multi_kill_count"), 1)
             for m in members] + [len(members)])
        merged["multi_kill"] = True
        merged["ai_transition_seconds"] = members[0].get(
            "ai_transition_seconds")
        merged["ai_edit"] = members[0].get("ai_edit")
        merged["speed_ramp"] = _speed_ramp(
            total_dur, rep["kill_time"] - start,
            merged["is_finale"],
            energy_curve=(music or {}).get("energy_curve"),
            shot_music_start=members[0]["output_start"],
            skillshot=merged["skillshot"])
        _safe_print(
            f"  [COMPOSITION] group {positions} merged into "
            f"one shot {merged.get('shot_id')} "
            f"({total_dur:.1f}s, kills={kill_times}, "
            f"emphasis={merged['group_emphasis_kill_times']})")
        out.append(merged)
        i += len(members)
    return out


def plan_shots(events, music, cfg, selected_kills=None,
               edit_plan=None, progress=None):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(music, dict):
        music = {}
    if not isinstance(events, (list, tuple)):
        events = []
    events = [e for e in events if isinstance(e, dict)
              and _safe_float(e.get("time")) is not None
              and _safe_float(e.get("time")) <= 86400.0]
    for e in events:
        e["time"] = max(0.0, _safe_float(e.get("time"), 0.0))
    pre_cfg = cfg["pre_kill_seconds"]
    post_cfg = cfg["post_kill_seconds"]
    duration = max(0.1, min(3600.0,
                   _safe_float(music.get("duration"), 0.1)))
    beats = [b for b in _float_list(music.get("beats_in"), sort=True)
             if 0.0 <= b <= duration + 60.0]
    downbeats = [b for b in _float_list(
        music.get("downbeats_in"), sort=True)
        if 0.0 <= b <= duration + 60.0]
    beats, downbeats = _extend_beat_grid(beats, downbeats,
                                         duration)
    climax = _safe_float(music.get("climax_t"), duration * 0.8)
    beat_period = None
    if len(beats) >= 2:
        gaps = [beats[i + 1] - beats[i]
                for i in range(len(beats) - 1)]
        gaps = [g for g in gaps if 0.2 < g < 1.5]
        if gaps:
            beat_period = sorted(gaps)[len(gaps) // 2]
    pre = pre_cfg
    if beat_period:
        n = max(1, round(pre_cfg / beat_period))
        cand = round(n * beat_period, 3)
        if 2.0 <= cand <= 7.0:
            pre = cand
    kills = [e for e in events if e.get("type") == "kill"]
    if not kills:
        kills = ([{"time": b, "type": "beat",
                   "skillshot": False, "multi_kill_count": 1}
                  for b in beats if b >= pre]
                 or [{"time": pre, "type": "beat",
                      "skillshot": False, "multi_kill_count": 1}])
    kills.sort(key=lambda e: e["time"])
    # fix99: AI master plan already chose which kills, in which
    # order.  The program must not re-sort or re-select them.
    ai_selected = [k for k in (selected_kills or [])
                   if isinstance(k, dict)
                   and _safe_float(k.get("time")) is not None]
    shot_dur = max(0.1, _snap_duration(
        max(0.1, pre + post_cfg), beats))
    max_shots = max(1, int((duration + 1e-6) // shot_dur))  # 26.0//5.2 float trap
    for k in kills:
        score = 0.0
        if k.get("skillshot"):
            score += 3.0
        mk = _safe_int(k.get("multi_kill_count"), 1)
        k["multi_kill_count"] = max(1, mk)
        mk = k["multi_kill_count"]
        if mk >= 2:
            score += 2.0 + 0.3 * (mk - 2)
        score += 0.5 * (k["time"] / max(duration, 1.0))
        # fix104: 窓内 (キル前pre秒〜後post秒) に主人公デスが
        # 入るキルは強く減点し、デスシーン混入を避ける。
        _db = _safe_float(k.get("protagonist_death_before_s"))
        _da = _safe_float(k.get("protagonist_death_after_s"))
        if (_db is not None and _db < pre_cfg) or \
                (_da is not None and _da < post_cfg + 0.5):
            score -= 10.0
            k["protagonist_death_in_window"] = True
        k["_score"] = score
    # Spread the selected kills across the match timeline.  A pure score
    # sort picked 5 late kills (clamped to the same source tail in the
    # 2026-12-16 failure).  Split the kill timeline into ``max_shots``
    # buckets and take the best-scoring kill in each bucket, then fill any
    # gaps by score with a distance requirement.  This guarantees temporal
    # coverage (early/mid/late) while keeping skill/multi-kill priority.
    t_min = kills[0]["time"]
    t_max = kills[-1]["time"]
    span = max(1e-6, t_max - t_min)
    n_buckets = max(1, max_shots)
    buckets = {}
    if len(kills) > 1:
        for k in kills:
            idx = int((k["time"] - t_min) / span * n_buckets)
            idx = max(0, min(n_buckets - 1, idx))
            buckets.setdefault(idx, []).append(k)
    else:
        buckets[0] = list(kills)
    # fix112: AI chose ALL kills; segment capacity must not
    # truncate them (montage_10: 13 selected -> max_shots 5-10).
    if ai_selected:
        max_shots = max(max_shots, len(ai_selected))
    selected_kills = list(ai_selected[:max_shots]) if ai_selected else []
    for idx in (sorted(buckets) if not ai_selected else []):
        cands = sorted(
            buckets[idx],
            key=lambda k: (-k.get("_score", 0.0), k["time"]))
        if cands:
            selected_kills.append(cands[0])
            if len(selected_kills) >= max_shots:
                break
    spacing_target = max(shot_dur, span / max(1, max_shots - 1))
    remaining = ([] if ai_selected else
                 [k for k in kills if k not in selected_kills])
    while remaining and len(selected_kills) < max_shots:
        best, best_total = None, None
        for k in remaining:
            if any(abs(k["time"] - sel["time"]) < shot_dur * 0.8
                   for sel in selected_kills):
                continue
            if selected_kills:
                nearest = min(abs(k["time"] - sel["time"])
                              for sel in selected_kills)
                diversity = min(1.5, nearest / spacing_target)
            else:
                diversity = 0.0
            total = k.get("_score", 0.0) + 3.0 * diversity
            if (best is None or total > best_total + 1e-9
                    or (abs(total - best_total) <= 1e-9
                        and k["time"] < best["time"])):
                best, best_total = k, total
        if best is None:
            break
        selected_kills.append(best)
        remaining.remove(best)
    if not selected_kills:
        selected_kills = kills[:max_shots]
    if not ai_selected:
        selected_kills.sort(key=lambda k: k["time"])
    # AI order: last shot is the finale the AI chose, even when
    # its kill time is not the latest.
    # fix101: AI edit plan execution.  The AI decided each
    # shot's length, pre-kill lead-in and which beat the cut /
    # kill lands on; the program only snaps to the measured
    # grid inside safe bounds (pre 2.0-5.5s, post >=0.8s).
    edit_rows = edit_plan if isinstance(edit_plan, list) else []
    def _edit_row(i):
        row = edit_rows[i] if i < len(edit_rows) else None
        return row if isinstance(row, dict) else {}
    ai_durs = []
    for i in range(len(selected_kills)):
        d = _safe_float(_edit_row(i).get("shot_duration_seconds"))
        _grp = _edit_row(i).get("group_kill_positions") or []
        _cap = 12.5 if len(_grp) > 1 else 6.5  # fix226 short
        ai_durs.append(
            max(SHOT_DURATION_MIN_S, min(_cap, d))
            if d is not None else shot_dur)
    if ai_durs and sum(ai_durs) > duration + 0.5 and duration > 0:
        scale = duration / sum(ai_durs)
        ai_durs = [max(2.8, round(d * scale, 3)) for d in ai_durs]
    # energy peaks inside the segment (for cut_on=energy_peak)
    _curve = music.get("energy_curve") or []
    energy_peaks = [
        round(i * 0.5, 3) for i in range(1, len(_curve) - 1)
        if _safe_float(_curve[i], 0.0) >= _safe_float(_curve[i - 1], 0.0)
        and _safe_float(_curve[i], 0.0) >= _safe_float(_curve[i + 1], 0.0)
        and _safe_float(_curve[i], 0.0) >= 0.6]
    shots, out_cursor = [], 0.0
    for i, k in enumerate(selected_kills):
        is_final = (i == len(selected_kills) - 1)
        erow = _edit_row(i)
        this_dur = ai_durs[i] if i < len(ai_durs) else shot_dur
        this_pre = pre
        _ep = _safe_float(erow.get("pre_kill_seconds"))
        if _ep is not None:
            this_pre = max(2.0, min(5.5, _ep,
                                    max(2.0, this_dur - 0.8)))
        cut_on = erow.get("cut_on")
        kill_on = erow.get("kill_on")
        # fix112: joint cut+kill grid placement.  montage_10
        # kill_downbeat_delta=[350,360,270,1120,240]ms because
        # the old code snapped the cut forward-only, then gave
        # up on the kill when the nearest downbeat fell outside
        # the pre-kill window.  The AI already decided cut_on /
        # kill_on / pre_kill; execution searches (cut, pre) pairs
        # that put BOTH on the measured grid, closest to the
        # AI's ask.  No clamp-and-continue: if no pair exists in
        # bounds, the AI values stand and the delta log shows it.
        cgrid = (downbeats if cut_on == "downbeat" else
                 beats if cut_on in ("beat", None) else
                 energy_peaks if cut_on == "energy_peak" else [])
        kgrid = (downbeats if kill_on == "downbeat" else
                 beats if kill_on == "beat" else [])
        if i == 0:
            out_cursor = 0.0
        pre_hi = min(5.5, this_dur - 0.8)
        if kgrid and pre_hi >= 2.0:
            ai_pre = this_pre
            best = None
            cut_cands = [out_cursor]
            if cgrid and i > 0:
                cut_cands = [g for g in cgrid
                             if out_cursor - (beat_period or 0.5)
                             <= g <= out_cursor
                             + (beat_period or 0.5) * 1.5]
                if not cut_cands:
                    cut_cands = [out_cursor]
            for cut_t in cut_cands:
                for kt in kgrid:
                    cand_pre = kt - cut_t
                    if 2.0 <= cand_pre <= pre_hi:
                        # Forward cut shifts accumulate and push
                        # the finale past the music end; penalise
                        # shift (and segment overflow) heavily.
                        cost = (abs(cand_pre - ai_pre)
                                + 2.0 * abs(cut_t - out_cursor)
                                + (10.0 if cut_t + this_dur
                                   > duration + 0.31 else 0.0))
                        if best is None or cost < best[0]:
                            best = (cost, cut_t, cand_pre)
            if best is not None:
                out_cursor = round(best[1], 3)
                this_pre = round(best[2], 3)
            elif cgrid and i > 0:
                near = min(cgrid, key=lambda g: abs(g - out_cursor))
                if abs(near - out_cursor) <= (beat_period or 0.5):
                    out_cursor = round(near, 3)
        elif cgrid and i > 0:
            near = min(cgrid, key=lambda g: abs(g - out_cursor))
            if abs(near - out_cursor) <= (beat_period or 0.5):
                out_cursor = round(near, 3)
        shot_dur_i = this_dur
        pre_i = this_pre
        start_src = max(0.0, k["time"] - pre_i)
        end_src = start_src + shot_dur_i
        # fix104: AI選択でもデスは映さない。キル後デスが窓内なら
        # デス0.25秒前で切る (キル後0.6秒は最低残す)。キル前
        # デスが窓内なら開始をデス後へ寄せる (pre>=2秒を守る)。
        _da = _safe_float(k.get("protagonist_death_after_s"))
        if _da is not None and _da < shot_dur_i - pre_i:
            end_src = max(k["time"] + 0.6,
                          k["time"] + _da - 0.25)
            shot_dur_i = round(end_src - start_src, 3)
        _db = _safe_float(k.get("protagonist_death_before_s"))
        if _db is not None and _db < pre_i and pre_i - _db >= 0.3:
            _new_start = k["time"] - _db + 0.3
            if k["time"] - _new_start >= 2.0:
                shot_dur_i = round(end_src - _new_start, 3)
                pre_i = round(k["time"] - _new_start, 3)
                start_src = _new_start
        shot_skillshot = bool(k.get("skillshot"))
        shots.append({
            "shot_id": f"shot-{i + 1:03d}",
            "events": [k],
            "start": start_src,
            "end": end_src,
            "anchor_time": k["time"],
            "kill_time": k["time"],
            "output_start": round(out_cursor, 3),
            "output_end": round(out_cursor + shot_dur_i, 3),
            "pre_kill_seconds": round(pre_i, 3),
            "ai_edit": dict(erow) if erow else None,
            "ai_transition_seconds": erow.get(
                "transition_seconds"),
            "ai_source": erow.get("source"),
            # fix130 battle-unit grouping allocation
            "shot_group_id": erow.get("shot_group_id"),
            "group_kill_positions": erow.get(
                "group_kill_positions"),
            "group_emphasis_positions": erow.get(
                "group_emphasis_positions"),
            "group_position": i,
            "ai_dominant_color": erow.get("dominant_color"),
            "is_finale": is_final,
            "skillshot": shot_skillshot,
            "multi_kill_count": max(
                1, _safe_int(k.get("multi_kill_count"), 1)),
            "multi_kill": max(
                1, _safe_int(k.get("multi_kill_count"), 1)) >= 2,
            "camera": {"style": "push_in" if is_final
                       else "orbit"},
            "speed_ramp": _speed_ramp(
                shot_dur_i, pre_i, is_final,
                energy_curve=music.get("energy_curve"),
                shot_music_start=out_cursor,
                skillshot=shot_skillshot),
        })
        out_cursor += shot_dur_i
    # fix130: execute the AI battle-unit grouping (merge or
    # cutless join with recorded reason).
    shots = _merge_grouped_shots(shots, music)
    _durs = [round(_safe_float(sh.get("output_end"), 0.0)
                   - _safe_float(sh.get("output_start"), 0.0), 3)
             for sh in shots]
    _sorted = sorted(_durs)
    _exec_metrics = {
        "shot_count": len(shots),
        "shot_durations_s": _durs,
        "shot_length_median_s": (
            _sorted[len(_sorted) // 2] if _sorted else None),
        "avg_cut_interval_s": (
            round(sum(_durs) / len(_durs), 2)
            if _durs else None),
        "merged_groups": sum(
            1 for sh in shots
            if sh.get("group_merge") == "merged"),
        "cutless_groups": len({
            tuple(sh.get("group_kill_positions") or [])
            for sh in shots
            if str(sh.get("group_merge") or "")
            .startswith("cutless")}),
    }
    (progress or _safe_print)(
        f"  [EXECUTION] metrics={_exec_metrics}")
    return {"shots": shots,
            "execution_metrics": _exec_metrics,
            "music": {"start": _safe_float(music.get("start"), 0.0),
                      "end": _safe_float(
                          music.get("end"),
                          _safe_float(music.get("start"), 0.0)
                          + duration),
                      "duration": duration, "bpm": music.get("bpm"),
                      "beats": beats, "downbeats": downbeats,
                      "climax_t": climax,
                      "energy_curve": music.get("energy_curve")},
            "config": cfg}


def solve_camera_for_shots(shot_plan, cfg):
    cfg = _sanitize_cfg(cfg)
    _music = shot_plan.get("music") if isinstance(
        shot_plan, dict) else None
    if isinstance(_music, dict):
        _bp = _beat_params(_music.get("beats") or [], 0.5)
        if _bp["period"]:
            cfg = dict(cfg)
            cfg["_beat_period"] = _bp["period"]
            cfg["_beat_first"] = _bp["first"]
    if not isinstance(shot_plan, dict):
        shot_plan = {"shots": []}
    if not isinstance(shot_plan.get("shots"), list):
        shot_plan["shots"] = []
    shot_plan["shots"] = [
        sh if isinstance(sh, dict) else {}
        for sh in shot_plan["shots"]]
    for _i, _sh in enumerate(shot_plan["shots"]):
        _sh.setdefault("shot_id", f"shot-{_i + 1:03d}")
        if not isinstance(_sh.get("camera"), dict):
            _sh["camera"] = {}
        if not isinstance(_sh.get("events"), (list, tuple)):
            _sh["events"] = []
        _sh["start"] = _clamp(_sh.get("start"), -60.0, 86400.0, 0.0)
        _sh["end"] = _clamp(
            _sh.get("end"), _sh["start"] + 0.3,
            _sh["start"] + 600.0, _sh["start"] + 0.3)
        _sh["anchor_time"] = _clamp(
            _sh.get("anchor_time"), _sh["start"] - 60.0,
            _sh["end"] + 60.0, _sh["start"])
    try:
        from . import camera_solver as cs
        has_solve_smooth = hasattr(cs, "solve_smooth")
    except Exception as _exc:
        _except_log("camera_solver_import", _exc, once=True)
        cs = None
        has_solve_smooth = False
    try:
        from .camera_presets import (
            generate_preset_keys, generate_sequence_keys,
            generate_free_keys, generate_segment_keys,
            apply_rate_limits, normalize_camera_jumps,
            resolve_camera_jump_times, apply_camera_jumps,
            compute_velocity_profile, CAMERA_PRESETS)
        has_presets = True
    except Exception as _exc:
        _except_log("camera_presets_import", _exc, once=True)
        CAMERA_PRESETS = {}
        has_presets = False

    def _yaw_sign(preset_name):
        spec = (CAMERA_PRESETS.get(preset_name)
                if isinstance(CAMERA_PRESETS, dict) else None)
        if not isinstance(spec, dict):
            return 0
        try:
            delta = (float(spec["offset_end"][0])
                     - float(spec["offset_start"][0]))
        except (KeyError, TypeError, ValueError, IndexError):
            return 0
        if delta > 1e-6:
            return 1
        if delta < -1e-6:
            return -1
        return 0

    def _consistent_preset(preset_name, direction_sign):
        """Never flip the orbit direction between consecutive shots."""
        ds = _yaw_sign(preset_name)
        if direction_sign and ds and ds != direction_sign:
            return "orbit_right" if direction_sign > 0 else "orbit_left"
        return preset_name

    def _pick_rule_preset(shot, idx, direction_sign, last_preset, usage):
        """Deterministic but per-shot varied 3D replay camera preset."""
        if not has_presets or not isinstance(CAMERA_PRESETS, dict) \
                or not CAMERA_PRESETS:
            return None
        if shot.get("is_finale"):
            pool = ["high_crane", "pull_back", "wide_establish"]
        elif shot.get("skillshot"):
            pool = ["close_quarter", "push_in", "low_hero"]
        elif shot.get("multi_kill") or _safe_int(
                shot.get("multi_kill_count"), 1) >= 2:
            pool = ["orbit_right", "low_hero", "close_quarter",
                    "high_crane"]
        elif idx == 0:
            pool = ["wide_establish", "high_crane", "orbit_right"]
        else:
            pool = ["push_in", "close_quarter", "high_crane",
                    "wide_establish", "low_hero", "pull_back",
                    "orbit_right"]
        pool = [p for p in pool if p in CAMERA_PRESETS] \
            or list(CAMERA_PRESETS.keys())
        pool = [_consistent_preset(p, direction_sign) for p in pool]
        pool = [p for p in pool if p in CAMERA_PRESETS]
        if not pool:
            return None
        filtered = [p for p in pool if p != last_preset] or pool
        best = min(
            range(len(filtered)),
            key=lambda j: (usage.get(filtered[j], 0),
                           (j - idx) % len(filtered)))
        return filtered[best]

    def _apply_ai_camera_jumps(keys, shot, kill_rel, total_dur):
        """fix229/236: AI camera_jumps -> keyframe step.

        Default transition=cut switches angle/dist/height
        in one key step at at_s (blur/flash add only a short
        render window; whip is the old continuous move, AI
        explicit only).  Applied after rate limits (limits
        must not smooth the jump away).  Beat anchor uses
        the measured beat
        grid + output_start; skill_hit uses the measured
        cast time when present.  Records + dropped reasons
        land on shot["camera"]["camera_jumps"] (direction
        JSON) and the log; no jumps -> keys unchanged."""
        jumps, dropped = normalize_camera_jumps(
            shot.get("ai_camera_jumps"))
        if not jumps and not dropped:
            return keys
        period = _safe_float(cfg.get("_beat_period"))
        first = _safe_float(cfg.get("_beat_first"))
        out_start = _safe_float(shot.get("output_start"))
        beat_times = None
        if period and period > 0 and first is not None \
                and out_start is not None:
            beat_times = []
            _b = first + int((out_start - first)
                             / period) * period
            while _b < out_start + total_dur + period:
                if 0.0 <= _b - out_start <= total_dur:
                    beat_times.append(
                        round(_b - out_start, 3))
                _b += period
        skill_hit_rel = None
        _cast = None
        for _k in ("ai_skill_cast_time", "skill_cast_time"):
            _cast = _safe_float(shot.get(_k))
            if _cast is not None:
                break
        if _cast is None:
            for _ev in shot.get("events") or []:
                if isinstance(_ev, dict):
                    _cast = _safe_float(
                        _ev.get("skill_cast_time"))
                    if _cast is not None:
                        break
        _anchor = _safe_float(shot.get("anchor_time"))
        if _cast is not None and _anchor is not None:
            _delta = _anchor - _cast
            if 0.0 <= _delta <= 3.0:
                skill_hit_rel = kill_rel - _delta
        resolved, dropped2 = resolve_camera_jump_times(
            jumps, kill_rel, total_dur,
            beat_times_rel=beat_times,
            skill_hit_rel=skill_hit_rel)
        keys, records = apply_camera_jumps(keys, resolved)
        shot["camera"]["camera_jumps"] = {
            "declared": jumps, "records": records,
            "dropped": dropped + dropped2}
        for _r in records:
            _safe_print(
                f"  [CAM-JUMP] {shot.get('shot_id')} "
                f"trigger={_r.get('trigger')} "
                f"anchor={_r.get('anchor')} "
                f"transition={_r.get('transition') or 'cut'} "
                f"at_rel={_r.get('at_s')}s "
                f"key_t={_r.get('key_t')} "
                f"prev_key_t={_r.get('prev_key_t')} "
                f"step={_r.get('step')} "
                f"duration={_r.get('duration_s')}s "
                f"yaw {_r.get('from', {}).get('yaw')}->"
                f"{_r.get('to', {}).get('yaw')} "
                f"pitch {_r.get('from', {}).get('pitch')}->"
                f"{_r.get('to', {}).get('pitch')} "
                f"dist {_r.get('from', {}).get('dist')}->"
                f"{_r.get('to', {}).get('dist')}"
                + (f" dropped={_r['dropped']}"
                   if _r.get("dropped") else ""))
        for _d in dropped + dropped2:
            _safe_print(
                f"  [CAM-JUMP-DROP] {shot.get('shot_id')} {_d}")
        return keys

    def _build_preset_keys(preset_name, shot, is_first_shot):
        keys = _build_preset_keys_inner(
            preset_name, shot, is_first_shot)
        kill_rel = max(0.1, shot["anchor_time"] - shot["start"])
        total_dur = max(0.3, shot["end"] - shot["start"])
        return _apply_ai_camera_jumps(
            keys, shot, kill_rel, total_dur)

    def _build_preset_keys_inner(preset_name, shot,
                                 is_first_shot):
        kill_rel = max(0.1, shot["anchor_time"] - shot["start"])
        total_dur = max(0.3, shot["end"] - shot["start"])
        if shot.get("ai_camera_mode") == "preset_sequence":
            keys = generate_segment_keys(
                shot.get("ai_camera_segments"),
                kill_rel=kill_rel, total_dur=total_dur,
                fps=cfg["fps"],
                dist_mult=shot.get("ai_camera_distance_mult"),
                beat_period=cfg.get("_beat_period"),
                yaw_offset_deg=_clamp(
                    shot.get("ai_camera_yaw_offset_deg"),
                    -30.0, 30.0, 0.0),
                base_yaw_deg=_clamp(
                    shot.get("ai_camera_base_yaw_deg"),
                    -180.0, 180.0, 0.0),
                pitch_deg=(shot.get("ai_camera_pitch_deg")
                           if isinstance(
                               shot.get("ai_camera_pitch_deg"),
                               (int, float)) else None))
            keys = apply_rate_limits(
                keys,
                yaw_rate_max=cfg.get("camera_yaw_rate_max"),
                pitch_rate_max=cfg.get(
                    "camera_pitch_rate_max"),
                angular_max=cfg.get("camera_angular_max"))
            return list(keys)
        if shot.get("ai_camera_mode") == "free":
            keys = generate_free_keys(
                shot.get("ai_camera_keyframes"),
                total_dur=total_dur, fps=cfg["fps"],
                beat_period=cfg.get("_beat_period"),
                base_yaw_deg=_clamp(
                    shot.get("ai_camera_base_yaw_deg"),
                    -180.0, 180.0, 0.0))
            keys = apply_rate_limits(
                keys,
                yaw_rate_max=cfg.get("camera_yaw_rate_max"),
                pitch_rate_max=cfg.get(
                    "camera_pitch_rate_max"),
                angular_max=cfg.get("camera_angular_max"))
            return list(keys)
        _vp = shot.get("ai_viewpoint_sequence")
        if isinstance(_vp, list) and len(_vp) >= 2:
            keys = generate_sequence_keys(
                _vp, kill_rel=kill_rel, total_dur=total_dur,
                fps=cfg["fps"],
                dist_mult=shot.get("ai_camera_distance_mult"),
                is_first_shot=is_first_shot,
                yaw_offset_deg=_clamp(
                    shot.get("ai_camera_yaw_offset_deg"),
                    -30.0, 30.0, 0.0),
                base_yaw_deg=_clamp(
                    shot.get("ai_camera_base_yaw_deg"),
                    -180.0, 180.0, 0.0),
                pitch_deg=(shot.get("ai_camera_pitch_deg")
                           if isinstance(
                               shot.get("ai_camera_pitch_deg"),
                               (int, float)) else None),
                height_transition=shot.get(
                    "ai_height_transition"))
            keys = apply_rate_limits(
                keys,
                yaw_rate_max=cfg.get("camera_yaw_rate_max"),
                pitch_rate_max=cfg.get(
                    "camera_pitch_rate_max"),
                angular_max=cfg.get("camera_angular_max"))
            if not isinstance(keys, (list, tuple)) or not keys:
                raise ValueError("sequence keys empty")
            return list(keys)
        keys = generate_preset_keys(
            preset_name,
            kill_rel=kill_rel,
            total_dur=total_dur,
            fps=cfg["fps"],
            dist_mult=shot.get("ai_camera_distance_mult"),
            is_first_shot=is_first_shot,
            yaw_offset_deg=_clamp(
                shot.get("ai_camera_yaw_offset_deg"),
                -30.0, 30.0, 0.0),
            base_yaw_deg=_clamp(
                shot.get("ai_camera_base_yaw_deg"),
                -180.0, 180.0, 0.0),
            pitch_deg=(shot.get("ai_camera_pitch_deg")
                       if isinstance(
                           shot.get("ai_camera_pitch_deg"),
                           (int, float)) else None),
            height_transition=shot.get("ai_height_transition"))
        keys = apply_rate_limits(
                keys,
                yaw_rate_max=cfg.get("camera_yaw_rate_max"),
                pitch_rate_max=cfg.get(
                    "camera_pitch_rate_max"),
                angular_max=cfg.get("camera_angular_max"))
        if not isinstance(keys, (list, tuple)) or not keys:
            raise ValueError("preset keys empty")
        return list(keys)

    preset_count = fallback_count = hermite_count = 0
    preset_sequence = []
    direction_sign = 0
    last_preset = None
    usage = {}
    for idx, shot in enumerate(shot_plan["shots"]):
        is_first_shot = (idx == 0)
        ai_preset = shot.get("ai_camera_preset")
        chosen = None
        chosen_source = "rules"
        if (isinstance(ai_preset, str) and ai_preset
                and has_presets and ai_preset in CAMERA_PRESETS):
            # fix210: AI preset executed as-is; program never
            # flips orbit direction to match previous shots.
            chosen = ai_preset
            chosen_source = "ai"
            if chosen == last_preset and not cfg.get("ai_required"):
                # Non-AI-required only: rule variety.  In production
                # the AI preset stands (diversity is gated at the
                # AI-output stage, fix110 repeat3 correction).
                _alt = _pick_rule_preset(
                    shot, idx, direction_sign, last_preset, usage)
                if _alt and _alt != chosen:
                    shot["camera"]["variety_adjusted_from"] = chosen
                    chosen = _alt
                    chosen_source = "rules"
        if chosen is None:
            if cfg.get("ai_required"):
                raise RuntimeError(
                    f"{shot.get('shot_id')}: ai_camera_presetが"
                    "無い/不正なため撮影しません（演出判断はAI必須）")
            chosen = _pick_rule_preset(
                shot, idx, direction_sign, last_preset, usage)
            chosen_source = "rules"
        applied = False
        for _attempt in range(2):
            if not chosen:
                break
            try:
                keys = _build_preset_keys(chosen, shot, is_first_shot)
                # fix210: AI base yaw vs actual first-key yaw.
                _ai_base = shot.get("ai_camera_base_yaw_deg")
                if isinstance(_ai_base, (int, float)) and keys:
                    _mode = shot.get("ai_camera_mode")
                    _first_preset = chosen
                    if _mode == "preset_sequence":
                        _segs = shot.get("ai_camera_segments") or []
                        if _segs and isinstance(_segs[0], dict):
                            _first_preset = _segs[0].get(
                                "preset", chosen)
                    elif isinstance(
                            shot.get("ai_viewpoint_sequence"),
                            list) and shot[
                            "ai_viewpoint_sequence"]:
                        _first_preset = shot[
                            "ai_viewpoint_sequence"][0]
                    _spec = CAMERA_PRESETS.get(_first_preset) or {}
                    _start_yaw = ((_spec.get("offset_start")
                                   or [0.0])[0])
                    _expected = (float(_ai_base)
                                 + _clamp(shot.get(
                                     "ai_camera_yaw_offset_deg"),
                                     -30.0, 30.0, 0.0)
                                 + float(_start_yaw or 0.0))
                    _actual = float(keys[0].get("yaw") or 0.0)
                    _diff = ((_actual - _expected + 180.0)
                             % 360.0) - 180.0
                    shot["camera"]["ai_base_yaw_deg"] = _ai_base
                    shot["camera"]["actual_first_yaw_deg"] = \
                        round(_actual, 3)
                    shot["camera"]["base_yaw_diff_deg"] = \
                        round(_diff, 3)
                    _safe_print(
                        f"  [CAM-YAW] {shot.get('shot_id')}: "
                        f"ai_base_yaw={_ai_base} "
                        f"actual_first_yaw={_actual:.2f} "
                        f"diff={_diff:.3f}deg")
                    if cfg.get("ai_required") and \
                            _mode != "free" and \
                            abs(_diff) > 0.5:
                        raise RuntimeError(
                            f"{shot.get('shot_id')}: AI撮影方向"
                            f"と実行方向の差{_diff:.2f}degが"
                            "0.5degを超えたため撮影しません"
                            "（fix210）")
                if not (isinstance(_ai_base, (int, float))
                        and keys):
                    # fix213: CAM-YAW was 0件 because this log
                    # only fired with numeric ai base yaw.
                    # Always log actual + reason (measurement).
                    _actual0 = (float(keys[0].get("yaw") or 0.0)
                                if keys else None)
                    shot["camera"]["actual_first_yaw_deg"] = (
                        round(_actual0, 3)
                        if _actual0 is not None else None)
                    shot["camera"]["base_yaw_diff_deg"] = None
                    _safe_print(
                        f"  [CAM-YAW] {shot.get('shot_id')}: "
                        f"ai_base_yaw={_ai_base!r} "
                        f"actual_first_yaw={_actual0} "
                        "diff=None reason="
                        + ("no_keys" if not keys else
                           "ai_base_yaw_missing_or_non_numeric")
                        + f" mode={shot.get('ai_camera_mode')}")
                shot["camera"]["scene_keyframes"] = keys
                shot["camera"]["key_count"] = len(keys)
                shot["camera"]["preset"] = chosen
                shot["camera"]["preset_source"] = chosen_source
                shot["camera"]["solver"] = f"ai_preset:{chosen}"
                shot["camera"]["velocity_profile"] = \
                    compute_velocity_profile(keys)
                ds = _yaw_sign(chosen)
                if ds:
                    direction_sign = ds
                last_preset = chosen
                usage[chosen] = usage.get(chosen, 0) + 1
                preset_sequence.append(chosen)
                preset_count += 1
                _safe_print(
                    f"  [CAM-AI] {shot.get('shot_id')}: "
                    f"preset={chosen}({chosen_source}) "
                    f"yaw_off={shot.get('ai_camera_yaw_offset_deg')} "
                    f"pitch={shot.get('ai_camera_pitch_deg')} "
                    f"dist_mult={shot.get('ai_camera_distance_mult')} "
                    f"track={shot.get('ai_camera_track_target')} "
                    f"occupancy={shot.get('ai_subject_occupancy_target_pct')}%"
                    + (f" pitch_clamp="
                       f"{shot.get('ai_pitch_clamp_log')}"
                       if shot.get("ai_pitch_clamp_log")
                       else ""))
                applied = True
                break
            except Exception as exc:
                _safe_print(f"[WARN] preset {chosen} failed "
                            f"({shot.get('shot_id')}): "
                            f"{type(exc).__name__}: {exc}")
                if cfg.get("ai_required"):
                    raise
                if chosen_source == "ai":
                    chosen = _pick_rule_preset(
                        shot, idx, direction_sign,
                        last_preset, usage)
                    chosen_source = "rules"
                else:
                    chosen = None
        if applied:
            continue
        if cfg.get("ai_required"):
            raise RuntimeError(
                f"{shot.get('shot_id')}: AIカメラキーを生成"
                "できませんでした（ルール代替で撮影しません）")
        pos = None
        for ev in shot["events"]:
            if not isinstance(ev, dict):
                continue
            p = ev.get("position")
            if isinstance(p, dict):
                pos = (_safe_float(p.get("x"), 0.0),
                       _safe_float(p.get("y"), 0.0),
                       _safe_float(p.get("z"), 0.0))
                break
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                pos = (_safe_float(p[0], 0.0),
                       _safe_float(p[1], 0.0),
                       _safe_float(p[2], 0.0) if len(p) > 2
                       else 0.0)
                break
        if pos is None:
            pos = (0.0, 0.0, 0.0)
        focus = (pos[0], pos[1] + 100.0, pos[2])
        keys = None
        if has_solve_smooth:
            try:
                keys = cs.solve_smooth(
                    desired=(0.0, 500.0, 900.0),
                    focus=focus, points=[focus], fov=57.5,
                    kill_times=[shot["anchor_time"]
                                - shot["start"]])
            except Exception as exc:
                _safe_print(f"[WARN] solve_smooth failed "
                            f"({shot.get('shot_id')}): "
                            f"{type(exc).__name__}: {exc}")
                keys = None
        if isinstance(keys, (list, tuple)) and len(keys) > 6:
            keys = list(keys)
            shot["camera"]["scene_keyframes"] = keys
            shot["camera"]["key_count"] = len(keys)
            shot["camera"]["solver"] = "hermite"
            if has_presets:
                try:
                    shot["camera"]["velocity_profile"] = \
                        compute_velocity_profile(keys)
                except Exception as _exc:
                    _except_log("velocity_profile", _exc,
                                once=True)
            hermite_count += 1
        else:
            fallback_count += 1
            kill_rel = max(0.1, shot["anchor_time"]
                           - shot["start"])
            dur = shot["end"] - shot["start"]
            keys = [
                {"t": 0.0, "yaw": 0.0, "pitch": 35.0,
                 "dist": 950.0, "zoom": 1.0},
                {"t": kill_rel, "yaw": 5.0, "pitch": 30.0,
                 "dist": 800.0, "zoom": 1.1},
                {"t": dur, "yaw": 10.0, "pitch": 35.0,
                 "dist": 900.0, "zoom": 1.0}]
            shot["camera"]["scene_keyframes"] = keys
            shot["camera"]["key_count"] = len(keys)
            shot["camera"]["solver"] = "fallback_stub"
    total = len(shot_plan["shots"])
    _safe_print(f"[INFO] camera: ai_preset={preset_count}, "
                f"hermite={hermite_count}, "
                f"fallback={fallback_count} (total={total}, "
                f"presets={','.join(preset_sequence) or 'none'})")
    for shot in shot_plan["shots"]:
        vp = (shot.get("camera") or {}).get("velocity_profile")
        if isinstance(vp, dict) and vp:
            _safe_print(
                f"  [VEL] {shot.get('shot_id')}: "
                f"max_vel={vp.get('max_velocity_deg_per_s')}deg/s, "
                f"max_accel="
                f"{vp.get('max_acceleration_deg_per_s2')}deg/s^2, "
                f"jumps={vp.get('velocity_change_frames')}")
    if cfg.get("replayonly_mode"):
        skipped = 0
        for shot in shot_plan["shots"]:
            solver = str((shot.get("camera") or {}).get(
                "solver", "") or "")
            if not solver.startswith(("ai_preset", "hermite")):
                shot["skip_render"] = True
                shot["skip_reason"] = (
                    f"replayonly_no_3d_camera (solver={solver})")
                skipped += 1
        if skipped:
            _safe_print(f"  [REPLAYONLY] {skipped} shots forced "
                        f"to placeholder (no 3D camera)")
    return shot_plan


_PROBE_CACHE = {}
_PROBE_CACHE_STATS218 = {"hit": 0, "miss": 0}


def _probe_video_info(path):
    # fix140 dedup: cache by path+mtime+size.
    if not path:
        return None
    _key = None
    try:
        _st = os.stat(str(path))
        _key = (os.path.abspath(str(path)), _st.st_mtime_ns, _st.st_size)
        if _key in _PROBE_CACHE:
            _PROBE_CACHE_STATS218["hit"] += 1
            return _PROBE_CACHE[_key]
        _PROBE_CACHE_STATS218["miss"] += 1
    except OSError:
        pass
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
    except Exception as _exc:
        # ffprobe 欠如/タイムアウト等。呼び出し側の既定値に倒す。
        _except_log("probe_video_info_run", _exc, once=True)
        return None
    try:
        data = json.loads(proc.stdout or "")
    except Exception as _exc:
        _except_log("probe_video_info_parse", _exc,
                    once=True)
        return None
    if not isinstance(data, dict):
        return None
    fmt = data.get("format")
    duration = _safe_float(
        fmt.get("duration") if isinstance(fmt, dict) else None,
        0.0)
    duration = max(0.0, duration)
    streams = data.get("streams")
    if not isinstance(streams, (list, tuple)):
        streams = []
    video = audio = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        if duration <= 0:
            duration = max(0.0, _safe_float(
                stream.get("duration"), 0.0))
        ct = stream.get("codec_type")
        disp = stream.get("disposition")
        is_pic = isinstance(disp, dict) and \
            _safe_int(disp.get("attached_pic"), 0) == 1
        if ct == "video" and video is None and not is_pic:
            _w = max(0, _safe_int(stream.get("width"), 0))
            _h = max(0, _safe_int(stream.get("height"), 0))
            if _w <= 0 or _h <= 0:
                continue
            _vdur = _safe_float(stream.get("duration"), 0.0) or 0.0
            if _vdur <= 0:
                _nb = _safe_float(stream.get("nb_frames"), 0.0) or 0.0
                _fps0 = _parse_fps(stream.get("avg_frame_rate"))
                if _nb > 0 and _fps0 > 0:
                    _vdur = _nb / _fps0
            video = {
                "width": _w, "height": _h,
                # fix209: SAR/pix_fmt/time_base for pre-concat
                # assert (attempt6 SAR 800:801 concat -22).
                "sar": stream.get("sample_aspect_ratio"),
                "pix_fmt": stream.get("pix_fmt"),
                "time_base": stream.get("time_base"),
                "codec": stream.get("codec_name"),
                "fps": _parse_fps(stream.get("r_frame_rate")),
                # fix115: video-stream duration.  Format duration
                # follows the (longer) audio stream when filmed
                # video ends early (montage_12: video 3.80s vs
                # format 5.13s), which inflated every declared
                # shot duration and shrank the xfade join by 9.3s.
                "video_duration": _vdur,
            }
        elif ct == "audio" and audio is None:
            audio = {
                "codec": stream.get("codec_name"),
                "channels": max(
                    1, _safe_int(stream.get("channels"), 2)),
                "sample_rate": max(
                    1, _safe_int(stream.get("sample_rate"), 48000)),
            }
    if not video:
        return None
    _info = {**video, "duration": duration, "audio": audio}
    if _key is not None:
        _PROBE_CACHE[_key] = _info
    return _info


def _has_audio(path):
    info = _probe_video_info(path)
    return bool(info and info.get("audio"))


def _has_audio_stream(path):
    """fix153: audio-stream presence for ANY media file,
    including audio-only wav.  _probe_video_info returns
    None when there is no video stream, so _has_audio
    could never pass for the assembled game track
    (montage_33: track built 9/10, present=false,
    BGM-only final, corr 0.9976).  Probe the audio
    stream directly; missing file / ffprobe failure /
    no audio stream -> False (explicit bgm_only)."""
    if not path:
        return False
    try:
        if not Path(str(path)).is_file():
            return False
    except (OSError, ValueError):
        return False
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "quiet", "-select_streams", "a",
             "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
    except Exception as _exc:
        _except_log("has_audio_stream_probe", _exc,
                    once=True)
        return False
    return any(line.strip() == "audio"
               for line in (proc.stdout or "").splitlines())


def _parse_fps(rate_str):
    if isinstance(rate_str, str) and "/" in rate_str:
        num_s, _, den_s = rate_str.partition("/")
        num = _safe_float(num_s)
        den = _safe_float(den_s)
        if num is None or den is None or num <= 0:
            return float(FPS)
        return num / max(1.0, den)
    out = _safe_float(rate_str)
    return out if out is not None and out > 0 else float(FPS)


def _looks_like_video(path):
    """True for a renderable video path (a .rofl is events only)."""
    if not path or not isinstance(path, (str, os.PathLike)):
        return False
    ext = Path(str(path)).suffix.lower()
    return ext in (".mp4", ".mov", ".mkv", ".webm", ".avi",
                   ".m4v", ".mpg", ".mpeg", ".wmv")


def _multiangle_use_replay(shots, index):
    """fix101: one source decision for multiangle.

    AI source choice wins; auto = skill/multi/finale on replay.
    Guarantee contrast (Aimin rule): with >=2 shots never all
    replay (montage_5 recording=0) and never all recording."""
    shots = [sh if isinstance(sh, dict) else {} for sh in (shots or [])]
    def _decide(sh):
        src = sh.get("ai_source")
        if src == "replay":
            return True
        if src == "recording":
            return False
        return bool(sh.get("skillshot") or sh.get("multi_kill")
                    or sh.get("is_finale"))
    decisions = [_decide(sh) for sh in shots]
    if len(shots) >= 2 and all(decisions):
        decisions[0] = False  # opening on recording (original size)
    if len(shots) >= 2 and not any(decisions):
        decisions[-1] = True  # finale on 3D replay
    if 0 <= index < len(decisions):
        return decisions[index]
    return False


def assign_render_sources(shot_plan, source_video, cfg,
                          progress=print):
    """Decide which visual source each shot uses.

    replayonly: only a replay *video* is allowed.  A recording is never
    used, even when it was passed to the pipeline.
    multiangle: when both a recording and a replay video exist, opening /
    transition shots stay on the recording and kill / skill / finale shots
    use the replay source.  Only replay shots are allowed to be resized by
    zoom/pan effects; recording shots keep their original framing.
    """
    progress = _wrap_progress(progress)
    if not isinstance(shot_plan, dict):
        shot_plan = {}
    if not isinstance(cfg, dict):
        cfg = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    sources = shot_plan.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    recording = sources.get("recording")
    replay = sources.get("replay")
    if not _looks_like_video(recording):
        recording = None
    if not _looks_like_video(replay):
        replay = None
    if not sources and _looks_like_video(source_video):
        if cfg.get("replayonly_mode"):
            replay = source_video
        else:
            recording = source_video
    mode = "replayonly" if cfg.get("replayonly_mode") else "multiangle"
    filmed = [sh for sh in shots if isinstance(sh, dict) and sh.get("filmed_3d")]
    if mode == "replayonly" and filmed and len(filmed) == len([sh for sh in shots if isinstance(sh, dict)]):
        # fix103: filmed shots must not keep skip_render from the
        # camera solver fallback (placeholder while diag says 3d).
        for sh in filmed:
            sh.pop("skip_render", None)
            sh.pop("skip_reason", None)
            sh["source_kind"] = "3d"
        diag = {"mode": mode, "recording_used": False, "replay_used": True,
                "recording_original_size": True, "replay_resized": True,
                "shot_sources": ["3d"] * len(shots), "filmed_3d": len(filmed)}
        progress(f"  [REPLAYONLY] Replay API撮影 {len(filmed)} shots (録画不使用)")
        shot_plan["render_sources"] = diag
        return shot_plan, diag
    if mode == "replayonly":
        if not replay:
            raise ValueError(
                "replayonly は純粋な3Dリプレイ映像のみ使用できます。"
                "録画は使用しません。3Dリプレイの動画を指定してください"
                "（.rofl はイベント抽出専用です）。")
        for shot in shots:
            if isinstance(shot, dict):
                shot["source_kind"] = "3d"
                shot["render_source"] = str(replay)
                shot.pop("skip_render", None)
                shot.pop("skip_reason", None)
        diag = {
            "mode": mode, "recording_used": False,
            "replay_used": True, "recording_original_size": True,
            "replay_resized": True,
            "shot_sources": ["3d"] * len(shots),
        }
        progress("  [REPLAYONLY] 3Dリプレイのみ使用 "
                 "(録画は不使用)")
    elif recording and replay:
        kinds = []
        for _i, shot in enumerate(shots):
            if not isinstance(shot, dict):
                kinds.append("recording")
                continue
            use_replay = _multiangle_use_replay(shots, _i)
            if shot.get("filmed_3d") and use_replay:
                kinds.append("3d"); continue
            if shot.get("filmed_3d") and not use_replay:
                # fix101: filmed in replayonly/cache but this
                # multiangle shot is recording by AI/rule decision
                shot["filmed_3d"] = False
                _map = shot.get("source_mapping") or {}
                shot["source_offset"] = _safe_float(
                    _map.get("offset"), 0.0) or 0.0
            kind = "3d" if use_replay else "recording"
            shot["source_kind"] = kind
            shot["render_source"] = str(
                replay if use_replay else
                (shot.get("mapped_source") or recording))
            kinds.append(kind)
        diag = {
            "mode": mode,
            "recording_used": "recording" in kinds,
            "replay_used": "3d" in kinds,
            "recording_original_size": True,
            "replay_resized": "3d" in kinds, "shot_sources": kinds,
            "contrast_ok": ("recording" in kinds
                            and "3d" in kinds),
        }
        progress(
            f"  [MULTIANGLE] recording={kinds.count('recording')} "
            f"shots, 3D replay={kinds.count('3d')} shots "
            "(recording original size, replay resize only)")
    elif replay:
        for shot in shots:
            if isinstance(shot, dict):
                shot["source_kind"] = "3d"
                shot["render_source"] = str(replay)
        diag = {
            "mode": mode, "recording_used": False,
            "replay_used": True, "recording_original_size": True,
            "replay_resized": True,
            "shot_sources": ["3d"] * len(shots),
        }
        progress("  [MULTIANGLE] 録画なし: 3Dリプレイのみ")
    elif recording:
        # fix103: contrast guarantee lives in assign, not only in
        # the filming filter.  Replay-API filming path lands here
        # (.rofl is not a video); if every shot was filmed (plan
        # reuse / cache), opening shot returns to the recording
        # so multiangle never becomes recording=0 again.
        _dict_shots = [sh for sh in shots if isinstance(sh, dict)]
        if len(_dict_shots) >= 2 and all(
                sh.get("filmed_3d") for sh in _dict_shots):
            _open = _dict_shots[0]
            _open["filmed_3d"] = False
            _map = _open.get("source_mapping") or {}
            _open["source_offset"] = _safe_float(
                _map.get("offset"), 0.0) or 0.0
            progress("  [MULTIANGLE] 全ショット撮影済みのため"
                     "冒頭を録画に戻し対比を保証")
        for shot in shots:
            if isinstance(shot, dict) and shot.get("filmed_3d"):
                shot.pop("skip_render", None)
                shot.pop("skip_reason", None)
                continue
            if isinstance(shot, dict):
                shot["source_kind"] = "recording"
                shot["render_source"] = str(
                    shot.get("mapped_source") or recording)
        _kinds = [("3d" if isinstance(sh, dict)
                   and sh.get("filmed_3d") else "recording")
                  for sh in shots]
        _contrast_ok = ("recording" in _kinds
                        and "3d" in _kinds)
        diag = {
            "mode": mode, "recording_used": "recording" in _kinds,
            # fix96: Replay API撮影済みショットがあるのに
            # replay_used=False /「3Dなし」と表示されていた。
            "replay_used": "3d" in _kinds,
            "recording_original_size": True,
            "replay_resized": "3d" in _kinds,
            "shot_sources": _kinds,
            "filmed_3d": _kinds.count("3d"),
            "contrast_ok": _contrast_ok,
        }
        if "3d" in _kinds:
            progress(
                f"  [MULTIANGLE] recording={_kinds.count('recording')} "
                f"shots, 3D replay={_kinds.count('3d')} shots "
                "(recording original size, replay resize only)")
        else:
            # filming failed / replay not open: honest diag, the
            # version still completes on recording only.
            progress("  [WARN] [MULTIANGLE] 3D撮影ショットなし: "
                     "録画のみ（原寸維持、対比なし contrast_ok=False）")
    else:
        # Backward-compatible fallback for synthetic/legacy callers: the
        # path is passed through and ffprobe will report a real error.
        kind = "3d" if cfg.get("replayonly_mode") else "recording"
        for shot in shots:
            if isinstance(shot, dict):
                shot["source_kind"] = kind
                shot["render_source"] = (
                    str(source_video) if source_video else None)
        diag = {
            "mode": mode, "recording_used": False,
            "replay_used": False, "recording_original_size": True,
            "replay_resized": False,
            "shot_sources": [kind] * len(shots),
        }
        progress("  [MULTIANGLE] 映像ソース未指定: "
                 "従来パスで継続")
    shot_plan["render_sources"] = diag
    return shot_plan, diag


def apply_kill_mapping(shot_plan, source_video, cfg, events=None,
                       progress=print, replay_present=False):
    """Map each recording shot's match-time kill to a real source position.

    * DOR folder metadata (ClipEvents/ReplayOffsets/TotalEvents/meta) is
      read automatically.  A selected highlight/clip inside a DOR folder
      falls back to the folder's full recording (or a containing clip).
    * Plain recordings use offset 0 (source time == match time).
    * Out-of-range kills raise KillMappingError instead of clamping to the
      source tail; duplicate/overlapping intervals are replaced with another
      kill or rejected with an explicit error.
    """
    progress = _wrap_progress(progress)
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot_plan, dict):
        shot_plan = {"shots": []}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    diag = {
        "mode": "skipped", "source": str(source_video) if source_video else None,
        "folder": None, "mapped": [], "replacements": [], "warnings": [],
    }
    if cfg.get("replayonly_mode"):
        diag["mode"] = "replayonly"
        shot_plan["kill_mapping"] = diag
        return shot_plan, diag
    if source_video:
        try:
            _is_dir_input = Path(str(source_video)).is_dir()
        except (OSError, ValueError, TypeError):
            _is_dir_input = False
        if _is_dir_input:
            _resolved, _dir_ctx = _killscene.resolve_recording_input(
                str(source_video))
            diag["folder"] = (_dir_ctx or {}).get("folder") or str(source_video)
            if _resolved:
                source_video = _resolved
            else:
                diag["reason"] = (
                    "recording folder has no renderable video: "
                    f"{source_video}")
                shot_plan["kill_mapping"] = diag
                return shot_plan, diag
    if not _looks_like_video(source_video):
        diag["reason"] = "recording video not provided"
        shot_plan["kill_mapping"] = diag
        return shot_plan, diag
    try:
        if not Path(str(source_video)).is_file():
            diag["reason"] = "recording file not found"
            shot_plan["kill_mapping"] = diag
            return shot_plan, diag
    except (OSError, ValueError):
        diag["reason"] = "recording path invalid"
        shot_plan["kill_mapping"] = diag
        return shot_plan, diag

    source_s = str(source_video)
    # probe_fn enables the main-app ``clip_end_minus_duration`` rule for DOR
    # clips whose real duration is longer than the declared window.
    context = _killscene.load_dor_context(
        source_s, probe_fn=_probe_video_info)
    diag["source"] = source_s
    diag["folder"] = context.get("folder")
    diag["json_status"] = context.get("json_status")
    diag["mode"] = (
        "dor_folder" if context.get("kind") == "dor"
        else "recording(offset=0)")
    for _warn in context.get("warnings") or []:
        if _warn and _warn not in diag["warnings"]:
            diag["warnings"].append(_warn)
        if _warn:
            progress(f"  [DOR] {_warn}")
    if context.get("kind") == "dor":
        src_norm = os.path.normcase(os.path.normpath(os.path.abspath(source_s)))
        known = False
        full = context.get("full") or {}
        if full.get("path") and os.path.normcase(os.path.normpath(
                os.path.abspath(full["path"]))) == src_norm:
            known = True
        for info in (context.get("clips") or {}).values():
            if isinstance(info, dict) and info.get("path") and \
                    os.path.normcase(os.path.normpath(
                        os.path.abspath(info["path"]))) == src_norm:
                known = True
                break
        if not known:
            warn = (f"選択素材 {Path(source_s).name} は DOR 対応表"
                    f"（ClipEvents/ReplayOffsets）に無いため、同じフォルダーの"
                    f"対応素材を自動使用します")
            diag["warnings"].append(warn)
            progress(f"  [MAPPING] {warn}")
            if full.get("path"):
                progress(f"  [MAPPING] フル録画を自動選択: "
                         f"{Path(full['path']).name}")
        progress(f"  [MAPPING] DORフォルダ: {context.get('folder')} "
                 f"(clips={len(context.get('clips') or {})}, "
                 f"full={'yes' if full.get('path') else 'no'}, "
                 f"events={len(context.get('events') or [])})")
    else:
        progress("  [MAPPING] DORメタデータなし: "
                 "素材時刻=試合時刻(offset 0)として範囲を検証")
        _ctx_reason = context.get("reason")
        if _ctx_reason:
            progress(f"  [MAPPING] 従来経路へフォールバック理由: "
                     f"{_ctx_reason}")

    duration_cache = {}

    def _duration(path):
        key = str(path)
        if key not in duration_cache:
            info = _probe_video_info(key)
            duration_cache[key] = (
                _safe_float(info.get("duration")) if info else None)
        return duration_cache[key]

    music = shot_plan.get("music") if isinstance(
        shot_plan.get("music"), dict) else {}
    energy_curve = music.get("energy_curve")
    mapped_records = []

    def _candidate_for_shot(shot, cands):
        """Return (candidate, mapping_result) or (None, reasons)."""
        reasons = []
        s = _safe_float(shot.get("start"), 0.0)
        e = _safe_float(shot.get("end"), s)
        a = _safe_float(shot.get("anchor_time"),
                        _safe_float(shot.get("kill_time"), s))
        for cand in cands:
            path = cand.get("path")
            if not path or not Path(path).is_file():
                reasons.append(f"{cand.get('name', '?')}: ファイルなし")
                continue
            dur = _duration(path)
            if dur is None or dur <= 0:
                reasons.append(
                    f"{cand.get('name', '?')}: 素材の尺を取得できません")
                continue
            offset = _safe_float(cand.get("offset"), 0.0) or 0.0
            try:
                res = _killscene.map_window_to_source(
                    s, e, a, offset, dur,
                    allow_start_pad=bool(cand.get("allow_start_pad")),
                    start_pad_limit=cfg.get("pre_roll_freeze_max", 5.0))
            except _killscene.KillMappingError as exc:
                reasons.append(f"{Path(str(path)).name}: {exc}")
                continue
            trial = dict(shot)
            trial["render_source"] = str(path)
            trial["source_offset"] = round(offset, 3)
            dups = _killscene.detect_duplicate_intervals(
                mapped_records + [trial], across_sources=True)
            if dups:
                d0 = dups[0]
                reasons.append(
                    f"{Path(str(path)).name}: 同一区間の重複 "
                    f"({d0.get('a')} と {d0.get('b')} overlap="
                    f"{d0.get('overlap')}s)")
                continue
            return cand, res, reasons
        return None, None, reasons

    def _make_replacement(shot, kill_ev, candidates_now):
        pre = max(cfg["pre_kill_seconds"],
                  _safe_float(shot.get("anchor_time"), 0.0)
                  - _safe_float(shot.get("start"), 0.0))
        shot_dur = max(0.1, _safe_float(shot.get("end"), 0.0)
                       - _safe_float(shot.get("start"), 0.0))
        t = _safe_float(kill_ev.get("time"))
        if t is None:
            return None
        out = dict(shot)
        out["events"] = [kill_ev]
        out["kill_time"] = t
        out["anchor_time"] = t
        out["start"] = max(0.0, t - pre)
        out["end"] = out["start"] + shot_dur
        out["skillshot"] = bool(kill_ev.get("skillshot"))
        mk = max(1, _safe_int(kill_ev.get("multi_kill_count"), 1))
        out["multi_kill_count"] = mk
        out["multi_kill"] = mk >= 2
        out["speed_ramp"] = _speed_ramp(
            shot_dur, pre, bool(out.get("is_finale")),
            energy_curve=energy_curve,
            shot_music_start=_safe_float(out.get("output_start"), 0.0),
            skillshot=out["skillshot"])
        out.pop("render_source", None)
        out.pop("mapped_source", None)
        out.pop("source_offset", None)
        out.pop("source_mapping", None)
        # fix130: a replacement kill is no longer the AI
        # grouped fight; drop stale group execution fields.
        for _gk in ("group_kill_positions",
                    "group_emphasis_positions",
                    "group_kill_times",
                    "group_emphasis_kill_times",
                    "group_member_shot_ids", "group_merge",
                    "group_internal_boundary"):
            out.pop(_gk, None)
        return out

    kill_candidates = [ev for ev in (events or [])
                       if isinstance(ev, dict) and ev.get("type") == "kill"
                       and _safe_float(ev.get("time")) is not None]
    for _shot_i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        # fix101: same multiangle decision as filming/assign, so
        # recording shots (incl. guaranteed opening) get mapped.
        if replay_present and _multiangle_use_replay(shots, _shot_i):
            shot["source_offset"] = 0.0
            continue
        sid = str(shot.get("shot_id", "?"))
        anchor = _safe_float(shot.get("anchor_time"),
                             _safe_float(shot.get("kill_time"), 0.0))
        _event_id = None
        for _ev in (shot.get("events") or []):
            if isinstance(_ev, dict) and _ev.get("event_id") is not None:
                _event_id = _ev.get("event_id")
                break
        cands = _killscene.candidate_sources(
            context, source_s, anchor_time=anchor, event_id=_event_id)
        cand, res, reasons = _candidate_for_shot(shot, cands)
        if cand is None and kill_candidates:
            existing_times = [
                _safe_float(other.get("anchor_time"), 0.0)
                for other in shots
                if isinstance(other, dict) and other is not shot]
            pre = max(cfg["pre_kill_seconds"],
                      _safe_float(shot.get("anchor_time"), 0.0)
                      - _safe_float(shot.get("start"), 0.0))
            shot_dur = max(0.1, _safe_float(shot.get("end"), 0.0)
                           - _safe_float(shot.get("start"), 0.0))
            best_opt = None
            tried_kills = set()
            for ev in kill_candidates:
                t = _safe_float(ev.get("time"))
                if t is None:
                    continue
                if abs(t - anchor) < 1e-6 or round(t, 3) in tried_kills:
                    continue
                if any(abs(t - et) < shot_dur * 0.8
                       for et in existing_times):
                    continue
                tried_kills.add(round(t, 3))
                repl = _make_replacement(shot, ev, cands)
                if repl is None:
                    continue
                _repl_event_id = None
                for _rev in (repl.get("events") or []):
                    if isinstance(_rev, dict) \
                            and _rev.get("event_id") is not None:
                        _repl_event_id = _rev.get("event_id")
                        break
                rcands = _killscene.candidate_sources(
                    context, source_s, anchor_time=t,
                    event_id=_repl_event_id)
                r_cand, r_res, _rr = _candidate_for_shot(repl, rcands)
                if r_cand is None:
                    continue
                min_dist = min(
                    [abs(t - et) for et in existing_times] or [9999.0])
                bonus = (1.0 if repl.get("skillshot") else 0.0) \
                    + (0.5 if repl.get("multi_kill") else 0.0)
                key = (min_dist + bonus, -t)
                if best_opt is None or key > best_opt[0]:
                    best_opt = (key, repl, ev, r_cand, r_res)
            if best_opt is not None:
                _k, repl, ev, cand, res = best_opt
                old_t = anchor
                new_t = _safe_float(ev.get("time"), anchor)
                message = (
                    f"{sid}: kill={old_t:.3f}s を素材へ対応付けできません"
                    f"（{' / '.join(reasons)}）。"
                    f"別キル kill={new_t:.3f}s へ差し替えます")
                diag["warnings"].append(message)
                diag["replacements"].append({
                    "shot_id": sid, "from": old_t, "to": new_t,
                    "reason": " / ".join(reasons),
                })
                progress(f"  [MAPPING] {message}")
                shot.clear()
                shot.update(repl)
                anchor = new_t
                shot_plan["shots"] = shots
        if cand is None:
            msg = (
                f"{sid} (kill={anchor:.3f}s) を素材位置へ対応付け"
                f"できません: {' / '.join(reasons) or '候補なし'}")
            progress(f"  [ERROR] [MAPPING] {msg}")
            raise _killscene.KillMappingError(msg)
        path = str(cand["path"])
        offset = round(_safe_float(cand.get("offset"), 0.0) or 0.0, 3)
        shot["render_source"] = path
        shot["mapped_source"] = path
        shot["source_offset"] = offset
        mapping_info = {
            "shot_id": sid,
            "kill_time": round(anchor, 3),
            "source": path,
            "source_name": Path(path).name,
            "source_offset": offset,
            "offset_basis": cand.get("offset_basis", ""),
            "candidate_kind": cand.get("kind", ""),
            "source_start": res["source_start"],
            "source_end": res["source_end"],
            "source_anchor": res["source_anchor"],
        }
        shot["source_mapping"] = mapping_info
        mapped_records.append(shot)
        diag["mapped"].append(mapping_info)
        progress(
            f"  [MAPPING] {sid}: kill={anchor:.3f}s -> "
            f"{Path(path).name} local={res['source_anchor']:.3f}s "
            f"(offset={offset:.3f}s, {cand.get('offset_basis', '')}) "
            f"window={res['source_start']:.3f}..{res['source_end']:.3f}s")
    shot_plan["kill_mapping"] = diag
    return shot_plan, diag


_LUT_VALIDATION_CACHE = {}


def _inspect_lut_cube(path):
    """Validate a 3D .cube LUT's black point and neutral cast.

    The three bundled cube LUTs (luts/warm.cube, greencut.cube, sun.cube)
    have lifted blacks and/or a magenta cast (warm black ->
    (0.070, 0.020, 0.070), which made every shot purple).  They are data
    files outside this app's editable scope, so corrupt cubes are skipped
    in code and the neutral-safe curves are used instead.
    """
    try:
        st = Path(str(path)).stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except (OSError, ValueError):
        return {"valid": False, "reason": "file not found"}
    cached = _LUT_VALIDATION_CACHE.get(key)
    if cached is not None:
        return cached
    size = None
    values = []
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split()
                if parts[0].upper() == "LUT_3D_SIZE":
                    try:
                        size = int(parts[1])
                    except (IndexError, ValueError):
                        size = None
                    continue
                if len(parts) >= 3:
                    nums = [_safe_float(p) for p in parts[:3]]
                    if all(n is not None for n in nums):
                        values.append(tuple(float(n) for n in nums))
                if len(values) > 1_000_000:
                    break
    except (OSError, ValueError):
        return {"valid": False, "reason": "read error"}
    if size is None or size < 2:
        result = {"valid": False, "reason": "LUT_3D_SIZE missing/invalid"}
    elif len(values) != size ** 3:
        result = {
            "valid": False,
            "reason": f"entry count {len(values)} != {size}^3",
            "size": size,
        }
    else:
        n = size
        black = values[0]
        white = values[-1]
        mid = n // 2
        mid_idx = mid + mid * n + mid * n * n
        midv = values[mid_idx]
        issues = []
        bmax = max(black)
        bspread = max(black) - min(black)
        if bmax > 0.04:
            issues.append(
                "黒浮き black=(%.4f,%.4f,%.4f) max=%.3f>0.04"
                % (black[0], black[1], black[2], bmax))
        if bspread > 0.035 and bmax > 0.015:
            issues.append(
                "黒に色被り black spread=%.3f" % bspread)
        if min(white) < 0.93:
            issues.append(
                "白飛び/白欠け white=(%.3f,%.3f,%.3f)"
                % (white[0], white[1], white[2]))
        # Magenta/purple cast: both R and B exceed G at mid grey, or G is
        # strongly depressed relative to both.
        if ((midv[0] - midv[1] > 0.04 and midv[2] - midv[1] > 0.04)
                or midv[1] < min(midv[0], midv[2]) - 0.08):
            issues.append(
                "中間グレーにマゼンタ/紫被り mid=(%.4f,%.4f,%.4f)"
                % (midv[0], midv[1], midv[2]))
        result = {
            "valid": not issues,
            "reason": "; ".join(issues) if issues else "ok",
            "size": n,
            "black": [round(v, 4) for v in black],
            "mid": [round(v, 4) for v in midv],
            "white": [round(v, 4) for v in white],
        }
    _LUT_VALIDATION_CACHE[key] = result
    return result


def audit_luts(cfg, progress=print):
    progress = _wrap_progress(progress)
    cfg = _sanitize_cfg(cfg)
    luts = cfg.get("luts") if isinstance(cfg.get("luts"), dict) else {}
    lut_dir = cfg.get("lut_dir", "luts")
    out = {}
    for name in ("warm", "greencut", "sun", "haze"):
        fname = luts.get(name)
        if not fname:
            continue
        try:
            p = Path(lut_dir) / str(fname)
            if not p.is_file():
                out[name] = {"path": str(p), "valid": False,
                             "reason": "file not found"}
                continue
            info = _inspect_lut_cube(str(p))
            out[name] = {"path": str(p), **info}
            if info.get("valid"):
                progress(f"  [LUT] {name} ({fname}) OK")
            else:
                progress(
                    f"  [LUT] {name} ({fname}) を無効化: "
                    f"{info.get('reason')} → LUTなしで続行")
        except (OSError, ValueError) as exc:
            out[name] = {"path": str(fname), "valid": False,
                         "reason": str(exc)}
    return out


def _select_lut(shot, cfg):
    if not isinstance(shot, dict):
        shot = {}
    if not isinstance(cfg, dict):
        cfg = {}
    # fix109: LUT choice is an AI creative decision.  No ai_lut
    # means no LUT; the program must not auto-select sun/warm/
    # greencut from shot flags.
    # fix215: fixed base LUT (AI global base_grade) wins over
    # per-shot lut so the base does not move shot to shot.
    _ai_lut = cfg.get("ai_base_lut") or shot.get("ai_lut")
    if not (isinstance(_ai_lut, str) and _ai_lut):
        return None
    name = _ai_lut
    luts = cfg.get("luts")
    fname = luts.get(name) if isinstance(luts, dict) else None
    if not fname or not isinstance(fname, (str, os.PathLike)):
        _degraded222("lut_missing",
                     f"{shot.get('shot_id')} ai_lut={name} "
                     "file missing; no LUT applied")
        return None
    lut_dir = cfg.get("lut_dir", "luts")
    if not isinstance(lut_dir, (str, os.PathLike)) or not lut_dir:
        lut_dir = "luts"
    try:
        p = Path(lut_dir) / fname
        if "'" in str(p) or "\x00" in str(p):
            return None
        if not p.is_file():
            _degraded222("lut_missing",
                         f"{shot.get('shot_id')} {p} absent")
            return None
        if not _inspect_lut_cube(str(p)).get("valid"):
            _degraded222("lut_invalid",
                         f"{shot.get('shot_id')} {p} invalid")
            return None
        return str(p)
    except (OSError, ValueError):
        return None


def _prepare_shot_timing(shot, source_duration, cfg):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    source_duration = max(
        0.0, _safe_float(source_duration, 0.0))
    # start/end/anchor_time are match-time coordinates; render_source may be
    # a DOR clip whose frame 0 is at source_offset in the match timeline.
    source_offset = _safe_float(shot.get("source_offset"), 0.0) or 0.0
    start_global = min(86400.0, _safe_float(shot.get("start"), 0.0))
    end_global = _safe_float(shot.get("end"), start_global)
    anchor_global = _safe_float(shot.get("anchor_time"), start_global)
    ss = start_global - source_offset
    to = end_global - source_offset
    anchor = anchor_global - source_offset
    pad_before = 0.0
    if ss < 0:
        pad_before = min(-ss, cfg["pre_roll_freeze_max"])
        ss = 0.0
    dur = min(600.0, to - ss)
    if dur <= 0:
        dur = cfg["min_shot_seconds"]
        if source_duration > 0:
            dur = min(dur, source_duration)
    if source_duration > 0:
        tol = 0.05
        # Never silently clamp an out-of-range kill/shot to the source tail
        # (that hid every kill behind the same last-5s logo/shop segment).
        if ss > source_duration + tol or (ss >= source_duration
                                          and ss > 0):
            raise ValueError(
                f"切り出し開始 {ss:.3f}s が素材範囲外です "
                f"(素材尺 {source_duration:.3f}s, "
                f"source_offset={source_offset:.3f}s)")
        if ss + dur > source_duration + tol:
            # fix202: filmed clip shorter than planned tail
            # (montage_48 shot-012: segment 9.433s vs source
            # 8.565s) -- trim the tail only when the kill
            # anchor itself is inside the source; a kill
            # outside the source still raises (never hide it).
            if ss <= anchor <= source_duration:
                dur = max(0.05, source_duration - ss)
                if isinstance(shot, dict):
                    shot["_segment_tail_clamped_s"] = round(
                        ss + (to - ss) - source_duration, 3)
            else:
                raise ValueError(
                    f"切り出し区間 {ss:.3f}..{ss + dur:.3f}s が素材尺 "
                    f"{source_duration:.3f}s を超えます "
                    f"(source_offset={source_offset:.3f}s)")
        if ss + dur > source_duration:
            dur = max(0.05, source_duration - ss)
    kill_rel = anchor - ss
    if kill_rel < 0 or kill_rel > dur:
        kill_rel = dur * 0.6
    kill_rel += pad_before
    total_dur = dur + pad_before
    return ss, dur, kill_rel, pad_before, total_dur


def _atempo_chain(speed):
    speed = _clamp(speed, 0.05, 16.0, 1.0)
    if 0.5 <= speed <= 2.0:
        return f"atempo={speed:.4f}"
    parts = []
    remaining = speed
    while remaining < 0.5:
        parts.append("atempo=0.5")
        remaining /= 0.5
    while remaining > 2.0:
        parts.append("atempo=2.0")
        remaining /= 2.0
    if abs(remaining - 1.0) > 1e-3:
        parts.append(f"atempo={remaining:.4f}")
    return ",".join(parts) if parts else "anull"



def _zoom_mode(cfg=None):
    """fix144: zoompan + 2x supersample geometry (montage_30
    crop integer-truncation shudder).  fix188: the 2x input
    geometry is kept (x/y still evaluated on the 3840-wide
    frame, so subpixel steps stay 0.5 output px), but
    zoompan now outputs w x h directly instead of s=2w x 2h
    plus a lanczos downscale, and the upscale is bicubic.
    VM interleaved A/B, identical 4s 1080p60 testsrc2 input,
    median of 3: legacy 7.62s -> fast 3.45s (-55% of the
    zoom stage; bicubic/bicubic 2x-out variant 5.78s).
    Smoothness (off-centre dot centroid vs ideal position,
    yuv420p): slow zoom dev_rms 0.46px fast vs 0.76px
    legacy, breath 0.44 vs 0.63, shot zoom 0.51 vs 0.82;
    zero-steps no worse.  1.5x/1x supersample measured
    worse (dev_rms 1.00/1.52, zero-steps 34/57 vs 6) and
    are NOT used.  Quality vs legacy, 30f testsrc2:
    PSNR 36.7dB (42.3dB after sigma=1 blur, closer to game
    footage), gradient-energy ratio 0.84/0.96; the
    conservative bicubic2x mode measures PSNR 49.3dB.
    MONTAGE_ZOOM_MODE / cfg zoom_mode: fast (default),
    bicubic2x (2x out, bicubic both ways), zoompan (exact
    fix144 legacy), crop (fix140).  All coexist."""
    mode = os.environ.get("MONTAGE_ZOOM_MODE") or (
        (cfg or {}).get("zoom_mode") if isinstance(cfg, dict)
        else None) or "fast"
    mode = str(mode).lower()
    return mode if mode in ("fast", "bicubic2x", "zoompan",
                            "crop") else "fast"


def _zoom_filter(z_expr, shake_x, shake_y, w, h, fps, cfg=None):
    _mode = _zoom_mode(cfg)
    if _mode in ("fast", "bicubic2x", "zoompan"):
        _up = "lanczos" if _mode == "zoompan" else "bicubic"
        _ow, _oh = (w, h) if _mode == "fast" else (2 * w, 2 * h)
        _down = ("" if _mode == "fast" else
                 f",scale={w}:{h}:flags="
                 + ("lanczos" if _mode == "zoompan"
                    else "bicubic"))
        return (f"scale={2*w}:{2*h}:flags={_up},"
                f"zoompan=z='{z_expr}':d=1:"
                f"x='iw/2-(iw/zoom/2)+2*({shake_x})':"
                f"y='ih/2-(ih/zoom/2)+2*({shake_y})':"
                f"s={_ow}x{_oh}:fps={fps}{_down}")
    def _conv(e):
        # fix142: crop w/h/x/y expressions have no `t`
        # variable (only n/pos); converting in_time -> t
        # made every camera_pulse shot and the grade zoom
        # breath fail with frame=0 / no packets (montage_30
        # shots 4-6 excluded, then _xfade_chain grade died).
        # in_time == n/fps in crop terms.
        e = str(e).replace("in_time", f"(n/{float(fps):.3f})")
        return re.sub(r"\bin\b", "n", e)
    z, sx, sy = _conv(z_expr), _conv(shake_x), _conv(shake_y)
    return (f"crop=w='trunc(iw/({z})/2)*2'"
            f":h='trunc(ih/({z})/2)*2'"
            f":x='trunc((iw-iw/({z}))/2+({sx}))/2*2'"
            f":y='trunc((ih-ih/({z}))/2+({sy}))/2*2',"
            f"scale={w}:{h}:flags=bicubic")  # fix140 bicubic; crop trunc is integer like zoompan, shudder not root-fixed, benchmark: crop2.6s vs zoompan9.2s per 4s 1080p60 (VM)

def _minterp_filter(fps):
    """fix188: slow-segment interpolation, default unchanged
    (mci/aobmc/bidir/vsbmc=1).  MONTAGE_MINTERP_ME=bilat
    measured -29% on VM (1s 1080p60 testsrc2 slow0.7:
    35.4s -> 25.2s; vsbmc=0 no gain 35.0s) but motion-
    estimation quality on real footage is unverified, so
    bilat is opt-in only, never the default."""
    me = os.environ.get("MONTAGE_MINTERP_ME", "bidir")
    if me not in ("bidir", "bilat"):
        me = "bidir"
    return (f",minterpolate=fps={fps}:mi_mode=mci"
            f":mc_mode=aobmc:me_mode={me}:vsbmc=1")


def _merihari_zoom_envelope(shot, kill_rel, fps):
    """fix218 pure: ffmpeg zoom envelope (added zoom,
    0 = base framing) from the AI's zoom_type / endpoint
    / merihari timings.  All values are the AI's; this
    only turns them into a smooth (no step/judder, snap
    uses an 80ms smoothstep) expression.  Times are
    seconds in shot time, T = in/fps."""
    fps = max(1.0, float(fps))
    T = f"(in/{fps:.3f})"
    end = kill_rel + float(shot["ai_zoom_endpoint_offset_s"])
    push = float(shot["ai_merihari_push_seconds"])
    hold_b = float(shot["ai_merihari_hold_before_s"])
    hold_a = float(shot["ai_merihari_hold_after_s"])
    pull = float(shot["ai_merihari_pull_seconds"])
    strength = float(shot["ai_merihari_strength"])
    peak = float(shot["ai_zoom_peak_pct"]) / 100.0
    profile = shot.get("ai_merihari_profile")
    ztype = shot.get("ai_zoom_type")
    ps = end - push
    hs = ps - hold_b
    he = end + hold_a

    def ss(u):
        return f"({u}*{u}*(3-2*{u}))"

    def clip_u(t0, dur):
        return (f"clip(({T}-({t0:.3f}))"
                f"/{max(dur, 0.01):.3f},0,1)")

    if profile == "hold_only" or ztype == "static_hold":
        return f"{peak * 0.5:.4f}"
    # anticipation dip during the static hold (static
    # profiles only): slight pull-back, then the push.
    dip = "0"
    if profile in ("static_push_hold",
                   "static_push_pull") and hold_b > 0.01:
        dip = (f"(-{0.18 * strength:.4f}*"
               f"{ss(clip_u(hs, hold_b))}*"
               f"(1-{ss(clip_u(ps, push))}))")
    expo = (1.0 if profile == "continuous_push"
            else 1.0 + 2.0 * strength)
    shape = f"pow({clip_u(ps, push)},{expo:.3f})"
    extra = "0"
    if ztype == "snap_cut":
        shape = ss(clip_u(end - 0.04, 0.08))
    elif ztype == "slow_push":
        shape = ss(clip_u(hs, hold_b + push))
        dip = "0"
    elif ztype == "pull_back_reveal":
        shape = f"(1-{ss(clip_u(hs, hold_b + push))})"
        dip = "0"
        if pull > 0.01:
            extra = f"(0.5*{ss(clip_u(he, pull))})"
        return f"{peak:.4f}*({shape}+{extra})"
    elif ztype == "orbit_zoom":
        win = (f"({ss(clip_u(ps, 0.2))}*"
               f"(1-{ss(clip_u(he, 0.2))}))")
        extra = (f"({0.18 * strength:.4f}*"
                 f"sin(2*PI*({T}-({ps:.3f}))"
                 f"/{max(push + hold_a, 0.4):.3f})*{win})")
    elif ztype == "dolly_zoom":
        extra = (f"(-{0.35 * strength:.4f}*exp(-pow("
                 f"({T}-({end + hold_a * 0.5:.3f}))"
                 f"/{max(0.15, hold_a * 0.5):.3f},2)))")
    elif ztype == "pull_then_push":
        mid = ps + push * 0.5
        dip = (f"(-{0.30:.4f}*"
               f"{ss(clip_u(hs, hold_b + push * 0.5))}*"
               f"(1-{ss(clip_u(mid, push * 0.5))}))")
        shape = (f"pow({clip_u(mid, push * 0.5)},"
                 f"{expo:.3f})")
    holdpull = "1"
    if pull > 0.01:
        holdpull = (f"(1-0.65*{ss(clip_u(he, pull))})")
    return (f"{peak:.4f}*(({dip}+{shape}+{extra})"
            f"*{holdpull})")


def _build_zoom_expr(shot, kill_rel, total_dur, fps, cfg):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    fps = _clamp(fps, 1, 240, FPS)
    kill_rel = min(3600.0, max(0.0, _safe_float(kill_rel, 0.0)))
    total_dur = min(3600.0, max(0.1, _safe_float(total_dur, 0.1)))
    kill_f = max(1, round(kill_rel * fps))
    dur_f = max(1, round(total_dur * fps))
    post_f = max(1, dur_f - kill_f)
    if shot.get("is_finale"):
        z_base = cfg["zoom_finale"][1]
        punch = cfg["punch_finale"]
        z_settle = z_base + punch * 0.85
    else:
        z_base = cfg["zoom_into_kill"][1]
        punch = cfg["punch_normal"]
        z_settle = z_base + punch * 0.30
    if shot.get("skillshot"):
        z_base = 1.0 + (z_base - 1.0) * SKILLSHOT_ZOOM_BOOST
        punch = punch * SKILLSHOT_ZOOM_BOOST
        z_settle = 1.0 + (z_settle - 1.0) * SKILLSHOT_ZOOM_BOOST
    if _safe_float(shot.get("ai_punch")) is not None:
        punch = _clamp(shot.get("ai_punch"), 0.0, 1.0, punch)
        z_settle = z_base + punch * 0.30
    elif cfg.get("ai_required") and "ai_punch" not in (
            shot.get(
                "ai_presentation_dropped_incomplete")
            or []):
        raise RuntimeError(
            f"{shot.get('shot_id')}: ai_punchが無いため描画"
            "しません（演出判断はAI必須）")
    # fix218: AI-judged merihari zoom envelope replaces
    # the flat quadratic buildup to the kill.  Endpoint is
    # the AI's approach_end/kill/post_kill/beat moment
    # (kill_rel + offset), shape is the AI zoom_type,
    # static hold -> push -> hold/pull timings and
    # strength are the AI's per scene.  No program
    # default/clamp: ai_required with missing/invalid
    # fields stops named; legacy non-AI rows keep the
    # old buildup (coexistence).
    _m218_fields = (
        "ai_zoom_type", "ai_zoom_endpoint_timing",
        "ai_zoom_endpoint_offset_s", "ai_zoom_peak_pct",
        "ai_merihari_profile", "ai_merihari_hold_before_s",
        "ai_merihari_push_seconds",
        "ai_merihari_hold_after_s",
        "ai_merihari_pull_seconds", "ai_merihari_strength")
    _m218_present = [f for f in _m218_fields
                     if shot.get(f) is not None]
    _merihari218 = None
    # fix233: a warn-accepted incomplete zoom/merihari
    # set was dropped whole at apply (flagged); run the
    # plain buildup instead of stopping.  An unflagged
    # missing set under ai_required still stops named.
    if (_m218_present or cfg.get("ai_required")) and not \
            shot.get("ai_merihari_dropped_incomplete"):
        _bad218 = [f for f in _m218_fields
                   if shot.get(f) is None]
        _ranges218 = {
            "ai_zoom_endpoint_offset_s": (-1.5, 1.5),
            "ai_zoom_peak_pct": (0.0, 30.0),
            "ai_merihari_hold_before_s": (0.0, 2.0),
            "ai_merihari_push_seconds": (0.10, 2.5),
            "ai_merihari_hold_after_s": (0.0, 2.0),
            "ai_merihari_pull_seconds": (0.0, 2.5),
            "ai_merihari_strength": (0.0, 1.0)}
        for _f218, (_lo218, _hi218) in _ranges218.items():
            _v218 = _safe_float(shot.get(_f218))
            if _v218 is None or not (_lo218 <= _v218
                                     <= _hi218):
                if _f218 not in _bad218:
                    _bad218.append(_f218)
        if shot.get("ai_zoom_type") not in (
                "approach_push", "snap_cut", "slow_push",
                "pull_back_reveal", "orbit_zoom",
                "dolly_zoom", "static_hold",
                "pull_then_push"):
            _bad218.append("ai_zoom_type")
        if shot.get("ai_zoom_endpoint_timing") not in (
                "approach_end", "kill", "post_kill",
                "beat"):
            _bad218.append("ai_zoom_endpoint_timing")
        if shot.get("ai_merihari_profile") not in (
                "static_push_hold", "static_push_pull",
                "push_hold_pull", "continuous_push",
                "hold_only"):
            _bad218.append("ai_merihari_profile")
        if _bad218:
            raise RuntimeError(
                f"{shot.get('shot_id')}: fix218 zoom/"
                f"merihari AIフィールド欠落/不正 "
                f"{sorted(set(_bad218))} のため描画しません"
                "（演出判断はAI必須、プログラム補完なし）")
        _merihari218 = _merihari_zoom_envelope(
            shot, kill_rel, fps)
        if shot.get("shot_id"):
            _safe_print(
                f"  [MERIHARI] {shot.get('shot_id')} "
                f"type={shot.get('ai_zoom_type')} "
                f"endpoint={shot.get('ai_zoom_endpoint_timing')}"
                f"{float(shot['ai_zoom_endpoint_offset_s']):+.2f}s"
                f" peak={shot.get('ai_zoom_peak_pct')}% "
                f"profile={shot.get('ai_merihari_profile')} "
                f"hold_b={shot.get('ai_merihari_hold_before_s')}"
                f" push={shot.get('ai_merihari_push_seconds')}"
                f" hold_a={shot.get('ai_merihari_hold_after_s')}"
                f" pull={shot.get('ai_merihari_pull_seconds')}"
                f" strength={shot.get('ai_merihari_strength')}")
    u_pre = f"clip(in/{kill_f},0,1)"
    buildup = (f"1.0+({z_base - 1.0:.4f})*"
               f"({u_pre}*{u_pre})")
    punch_half = max(1, int(cfg.get("punch_half_frames", 12)))
    punch_expr = (f"{punch:.4f}*"
                  f"clip(1-abs(in-{kill_f})/{punch_half},0,1)")
    u_post = f"clip((in-{kill_f})/{post_f},0,1)"
    post = (f"({z_settle - z_base:.4f})*"
            f"({u_post}*{u_post}*(3-2*{u_post}))")
    if _merihari218 is not None:
        # envelope already carries hold/pull after the
        # endpoint; punch at the kill remains the AI's
        # separate impact term.
        expr = f"1.0+{_merihari218}+{punch_expr}"
    else:
        expr = f"{buildup}+{punch_expr}+{post}"
    # fix130 push-in profile: +20-35%/s for 1-2.5s with an
    # accelerating curve into the kill, then pull back
    # (janetto climax push).  Rate/duration are the AI's,
    # clamped here to the measured execution bounds; total
    # added zoom is capped so the victim stays in frame.
    _rate = _safe_float(shot.get("ai_push_in_rate_pct_per_s"))
    if _rate is not None and _rate > 0:
        _rate = max(PUSH_RATE_RANGE[0],
                    min(PUSH_RATE_RANGE[1], _rate))
        _pdur = _clamp(shot.get("ai_push_in_duration_s"),
                       PUSH_DURATION_RANGE[0],
                       PUSH_DURATION_RANGE[1],
                       PUSH_DEFAULT_DURATION_S)
        _amp = min(0.35, _rate * _pdur / 100.0)
        _push_f = max(2.0, _pdur * fps)
        _u = (f"clip((in-({kill_f}-{_push_f:.1f}))"
              f"/{_push_f:.1f},0,1)")
        _curve = shot.get("ai_push_in_curve")
        if _curve == "linear":
            _shape = _u
        elif _curve in ("ease_in_out", "smoothstep"):
            _shape = f"({_u}*{_u}*(3-2*{_u}))"
        elif _curve == "ease_out":
            # fix233: fast start, settle into the kill.
            _shape = f"(1-(1-{_u})*(1-{_u}))"
        else:  # accelerate / ease_in (fix233: same shape)
            _shape = f"({_u}*{_u})"
        if shot.get("ai_pull_back_after_push", True):
            _pull_f = max(2.0, _pdur * 0.8 * fps)
            _v = f"clip((in-{kill_f})/{_pull_f:.1f},0,1)"
            expr += (f"+{_amp:.4f}*{_shape}"
                     f"*(1-{_v}*{_v}*(3-2*{_v}))")
        else:
            expr += f"+{_amp:.4f}*{_shape}"
    # fix130 grouped shot: punch also fires at the other
    # AI-chosen emphasis kills inside the one-cut shot.
    _emph_times = shot.get("group_emphasis_kill_times") or []
    _start = _safe_float(shot.get("start"), 0.0)
    for _t in _emph_times:
        _rel = _safe_float(_t)
        if _rel is None:
            continue
        _rel -= _start
        if abs(_rel - kill_rel) < 0.05 or not (
                0.0 <= _rel <= total_dur):
            continue
        _ef = max(1, round(_rel * fps))
        expr += (f"+{punch:.4f}*"
                 f"clip(1-abs(in-{_ef})/{punch_half},0,1)")
    # fix127: skill-timed camera techniques.  Gaussian /
    # smoothstep envelopes only (no zoom step = no judder).
    # Recording shots never reach here (framing untouched).
    _tech = shot.get("ai_techniques") or []
    if "fx_skill_push" in _tech \
            or "fx_skill_anticipation_zoom" in _tech \
            or "fx_skill_release" in _tech:
        _cf = max(1.0, _skill_center(shot, kill_rel, cfg=cfg)
                  * fps)
        if "fx_skill_push" in _tech:
            _w = max(2.0, 0.12 * fps)
            expr += (f"+0.08*exp(-pow((in-{_cf:.1f})"
                     f"/{_w:.1f},2))")
        if "fx_skill_anticipation_zoom" in _tech:
            _pre_f = max(2.0, 0.50 * fps)
            _rel_f = max(2.0, 0.20 * fps)
            expr += (
                f"+0.035*clip((in-{_cf - _pre_f:.1f})"
                f"/{_pre_f:.1f},0,1)"
                f"*exp(-pow(clip(in-{_cf:.1f},0,9999)"
                f"/{_rel_f:.1f},2))")
        if "fx_skill_release" in _tech:
            _w = max(2.0, 0.18 * fps)
            expr += (f"-0.04*exp(-pow((in-{_cf + _w:.1f})"
                     f"/{_w:.1f},2))")
    return expr


def _build_lut_curves(lut_name):
    # fix104: 旧カーブはRGBを大きくずらし (greencutは緑+0.08/
    # 青-0.08) 紫・マゼンタ被りで見づらかった (montage_6)。
    # ほぼ中立の弱い暖色/コントラストだけにし、色は素材本来を守る。
    if lut_name == "warm":
        return ("curves="
                "r='0/0 0.4/0.42 0.8/0.82 1/1':"
                "g='0/0 0.4/0.40 0.8/0.80 1/1':"
                "b='0/0 0.4/0.38 0.8/0.78 1/0.98'")
    if lut_name == "greencut":
        return ("curves="
                "r='0/0 0.4/0.41 0.8/0.81 1/1':"
                "g='0/0 0.4/0.40 0.8/0.80 1/1':"
                "b='0/0 0.4/0.39 0.8/0.79 1/0.99'")
    if lut_name == "sun":
        return ("curves="
                "r='0/0 0.4/0.43 0.8/0.83 1/1':"
                "g='0/0 0.4/0.41 0.8/0.81 1/1':"
                "b='0/0 0.4/0.39 0.8/0.79 1/0.98'")
    if lut_name == "haze":
        # fix160 white-haze candidate (AI-chosen only):
        # lifted blacks + brighter mids, slight cool top.
        return ("curves="
                "r='0/0.03 0.4/0.45 0.8/0.84 1/1':"
                "g='0/0.03 0.4/0.46 0.8/0.85 1/1':"
                "b='0/0.04 0.4/0.47 0.8/0.86 1/1'")
    return None


def _pulse_env_expr(time_var, phase, period):
    """fix118 smooth beat-pulse envelope for ffmpeg expressions.

    ((cos(2pi*(t-phase)/period)+1)/2)^2: peaks 1.0 on the beat,
    0 at the midpoint, derivative continuous everywhere.  Shared
    by global grade, camera_pulse and effect_pulse so every beat
    effect uses the same flicker-safe envelope."""
    return (f"pow((cos(2*PI*({time_var}-{phase:.3f})"
            f"/{period:.3f})+1)/2,2)")


def _beat_params(beat_times, strength=0.5):
    # fix101: strength is the AI output-plan beat_pulse (0-1);
    # 0.5 reproduces the previous fixed amplitude.
    empty = {"period": None, "first": None,
             "brightness_expr": None,
             "zoom_breath_expr": None}
    bt = [b for b in _float_list(beat_times, sort=True)
          if 0.0 <= b <= 86400.0]
    if len(bt) < 2:
        return empty
    gaps = [bt[i + 1] - bt[i] for i in range(len(bt) - 1)]
    gaps = [g for g in gaps if 0.15 < g < 2.0]
    if not gaps:
        return empty
    period = sorted(gaps)[len(gaps) // 2]
    if not (0.15 < period < 2.0):
        return empty
    first = bt[0]
    # fix118: raised-cosine-squared envelope.  The old half-wave
    # rectified cos^8 had a 39ms half-width at BPM200 and an abs()
    # kink, producing ON/OFF jump pairs every beat (montage_14:
    # jump_frames in pairs ~18 frames apart, all in shot-001
    # effect_pulse/flash).  ((cos+1)/2)^2 is C1-smooth over the
    # whole period (half-width ~109ms at 0.3s) with no kink.
    # AI strength still scales the effect; caps below are the
    # execution-layer flicker safety limit only.
    def _pulse(time_var):
        return _pulse_env_expr(time_var, first, period)
    _st = _clamp(strength, 0.0, 1.0, 0.5)
    if _st <= 0.0:
        # fix156: AI beat_pulse=0 is a true no-op; emitting
        # eq brightness=0 + a full 2x-supersample zoompan
        # breath over the whole montage wasted grade time
        # (montage_34 xfade_grade 182s/2 rounds).
        return {"period": period, "first": first,
                "brightness_expr": None,
                "zoom_breath_expr": None}
    brightness = f"{0.020 * _st:.4f}*{_pulse('t')}"
    breath = f"1.0+{0.012 * _st:.4f}*{_pulse('in_time')}"
    return {
        "period": period, "first": first,
        "brightness_expr": brightness,
        "zoom_breath_expr": breath,
    }



def _degraded222(kind, message, progress=None):
    """fix222: fallback that changes the finished video
    is explicit: [DEGRADED] log + progress record.
    Never silent, never labelled clean-complete."""
    msg = f"  [DEGRADED] {kind}: {message}"
    if progress is not None:
        try:
            progress(msg)
        except Exception:
            pass
    _prog = globals().get("_ACTIVE_PROGRESS221")
    if _prog is not None:
        try:
            _prog.degraded_note(kind, str(message))
        except Exception:
            pass
    return msg

def _cinema_bar222(shot=None, cfg=None):
    v = None
    if isinstance(shot, dict):
        v = _safe_float(shot.get("ai_cinema_bar_fraction"))
    if v is None and isinstance(cfg, dict):
        v = _safe_float(cfg.get("cinema_bar_fraction"))
    if v is None or abs(v - CINEMA_BAR_DEFAULT) < 1e-6:
        v = CINEMA_BAR_DEFAULT
    return max(0.0, min(CINEMA_BAR_MAX, v))

def _skillshot_pulse(shot, kill_rel, cfg=None):
    """fix114: execute the AI skillshot emphasis/colour/timing.

    Returns (center_s, saturation_amp, ca_extra_px) or None when
    the AI fields are absent (non-AI path).  cfg=None keeps the
    fix114 legacy offsets (pre_kill = kill-0.35s) for old callers
    /tests; render paths pass cfg (fix125): pre_kill is the
    skill cast itself, approx. 1.5s before the kill, an AI
    beat index (ai_skillshot_beat_index / ai_beat_index) wins
    when it lands inside the shot, and the centre is snapped
    to the measured beat grid (cfg _beat_period/_beat_first +
    shot output_start) so the flash lands on a beat.  Whether
    /how strong/what colour stays the AI's per-shot decision;
    amplitudes are safety clamps only."""
    if not isinstance(shot, dict):
        return None
    emph = _safe_float(shot.get("ai_skillshot_emphasis"))
    timing = shot.get("ai_skillshot_timing")
    if emph is None or timing not in (
            "pre_kill", "kill", "post_kill"):
        return None
    emph = max(0.0, min(1.0, emph))
    kill_rel = _safe_float(kill_rel, 0.0)
    if cfg is None:
        offset = {"pre_kill": -0.35, "kill": 0.0,
                  "post_kill": 0.30}[timing]
        center = max(0.0, kill_rel + offset)
        return center, round(0.30 * emph, 4), int(round(6 * emph))
    offset = {"pre_kill": -1.5, "kill": 0.0,
              "post_kill": 0.30}[timing]
    center = max(0.0, kill_rel + offset)
    # fix125: a measured/approx skill-cast time (match time,
    # replay_events.skill_cast_time_for_kill) beats the 1.5s
    # approximation when present on the shot/its kill event.
    _cast = None
    for _k in ("ai_skill_cast_time", "skill_cast_time"):
        _cast = _safe_float(shot.get(_k))
        if _cast is not None:
            break
    if _cast is None:
        for _ev in shot.get("events") or []:
            if isinstance(_ev, dict):
                _cast = _safe_float(_ev.get("skill_cast_time"))
                if _cast is not None:
                    break
    _anchor = _safe_float(shot.get("anchor_time"))
    if _cast is not None and _anchor is not None \
            and timing == "pre_kill":
        _delta = _anchor - _cast
        if 0.0 <= _delta <= 3.0:
            center = max(0.0, kill_rel - _delta)
    period = _safe_float((cfg or {}).get("_beat_period"))
    first = _safe_float((cfg or {}).get("_beat_first"))
    out_start = _safe_float(shot.get("output_start"))
    if period and period > 0 and first is not None \
            and out_start is not None:
        beat_idx = None
        for _k in ("ai_skillshot_beat_index", "ai_beat_index",
                   "skillshot_beat_index"):
            beat_idx = _safe_float(shot.get(_k))
            if beat_idx is not None:
                break
        if beat_idx is not None:
            cand = first + beat_idx * period - out_start
            if 0.0 <= cand <= kill_rel + 0.5:
                center = cand
            else:
                # fix222: out-of-range beat_index is never
                # silently discarded/clamped.
                shot["ai_beat_index_out_of_range"] = {
                    "beat_index": beat_idx,
                    "candidate_center": round(cand, 3),
                    "kill_rel": kill_rel}
                _degraded222(
                    "beat_index_out_of_range",
                    f"{shot.get('shot_id')} beat_index="
                    f"{beat_idx} cand={cand:.3f} outside "
                    f"[0,{kill_rel + 0.5:.3f}]; unsnapped "
                    "AI timing kept")
        # fix222: 音ハメ snap only when AI chose it
        # (beat_effect != none / explicit snap flag);
        # otherwise AI timing stands unsnapped.
        _snap = shot.get("ai_beat_snap")
        if _snap is None:
            # AI rows always carry beat_effect (required);
            # "none" is the AI no-snap choice. Absent =
            # legacy plan, keep historical snap.
            _snap = shot.get("ai_beat_effect") != "none"
        if _snap:
            snapped = first + round(
                (out_start + center - first) / period) * period
            center = max(0.0, snapped - out_start)
    return (round(center, 3), round(0.30 * emph, 4),
            int(round(6 * emph)))


# fix125: ai_skillshot_color -> colorbalance wash (shadows/
# highlights rgb offsets at emphasis=1; scaled by emphasis).
_SKILLSHOT_WASH = {
    "gold": (0.14, 0.05, -0.10),
    "violet": (0.08, -0.05, 0.14),
    "cyan": (-0.06, 0.06, 0.14),
    "orange": (0.14, 0.02, -0.08),
    "red": (0.16, -0.04, -0.06),
    # fix130 dominant-colour plan colours beyond the
    # skillshot palette (teal river / white mist / mono).
    "teal": (-0.08, 0.08, 0.10),
    "white": (0.06, 0.06, 0.06),
    "mono": (0.0, 0.0, 0.0),
}


def _skillshot_fx(shot, kill_rel, cfg=None):
    """fix125: fx_skill_glow / color_wash execution plan.

    Audit: ai_skillshot_color never reached any filter, the
    3D path (_build_shot_filters) ignored emphasis/timing/
    colour entirely, and no glow was timed to the skill.
    Returns dict(center, emphasis, color, glow_opacity) or
    None.  Glow/wash fire when the AI emphasis is meaningful
    (>0.05), when the AI named fx_skill_glow/color_wash in
    ai_techniques, or on a legacy non-AI skillshot shot."""
    if not isinstance(shot, dict):
        return None
    tech = shot.get("ai_techniques") or []
    named = any(t in ("fx_skill_glow", "color_wash",
                      "col_color_wash") for t in tech)
    emph = _safe_float(shot.get("ai_skillshot_emphasis"))
    # fix222: effect_enhance_* is the wash authority.
    _enh = _safe_float(
        shot.get("ai_effect_enhance_strength"))
    if emph is None and (named or shot.get("skillshot")
                         or (_enh or 0) > 0):
        emph = 0.6  # execution constant; AI chose the effect
    if emph is None:
        return None
    emph = max(0.0, min(1.0, emph))
    if emph <= 0.05:
        if not named and not (_enh or 0) > 0:
            return None
        if named:
            emph = 0.6  # AI named the effect
    probe = dict(shot)
    probe["ai_skillshot_emphasis"] = emph
    if probe.get("ai_skillshot_timing") not in (
            "pre_kill", "kill", "post_kill"):
        probe["ai_skillshot_timing"] = "pre_kill"
    pulse = _skillshot_pulse(probe, kill_rel, cfg=cfg or {})
    if pulse is None:
        return None
    # fix130: the global dominant-colour allocation wins
    # when present (it is the AI's per-clip colour plan);
    # otherwise the per-shot skillshot colour executes.
    color = shot.get("ai_dominant_color")
    if color not in _SKILLSHOT_WASH:
        color = shot.get("ai_skillshot_color")
    if color not in _SKILLSHOT_WASH:
        color = "cyan"
    return {"center": pulse[0], "emphasis": emph,
            "color": color,
            "effect_enhance_strength": _enh,
            "effect_enhance_window_before": _safe_float(
                shot.get(
                    "ai_effect_enhance_window_before")),
            "effect_enhance_window_after": _safe_float(
                shot.get(
                    "ai_effect_enhance_window_after")),
            "glow_opacity": round(min(0.32, 0.30 * emph), 3)}


def _skillshot_wash_filter(fx):
    """fix215 color_wash: effect pixels only.

    Was fix125 whole-screen colorbalance (base moved shot to
    shot). Now the AI emphasis lifts saturation/brightness
    only inside the luminance x saturation effect mask
    (HUD/minimap excluded), hue preserved. AI colour name is
    kept in the plan/log; execution no longer tints the base.
    """
    if not fx:
        return None
    try:
        from . import effect_peak as _ep
    except Exception as _exc:
        _except_log("skillshot_wash_import", _exc, once=True)
        return None
    # fix222: explicit AI strength wins; explicit 0 =
    # no enhancement (legitimate), absent = legacy
    # emphasis-driven wash for old plans/tests.
    _enh = fx.get("effect_enhance_strength")
    if _enh is not None:
        e = max(0.0, min(1.0, float(_enh)))
        if e <= 0.0:
            return None
    else:
        e = fx["emphasis"]
    branch = (f"eq=saturation={1 + 0.45 * e:.3f}"
              f":brightness={0.06 * e:.3f}")
    return _ep.effect_mask_graph(
        "w", branch, fx["center"], 0.20,
        window_before=fx.get(
            "effect_enhance_window_before"),
        window_after=fx.get(
            "effect_enhance_window_after"))


def _skillshot_glow_graph(fx, w, h, sigma, opacity=None):
    """fix125 fx_skill_glow: half-res blurred copy, alpha
    faded in/out around the skill centre (>=180ms fades, no
    on/off step), capped alpha, overlaid on the base."""
    op = fx["glow_opacity"] if opacity is None else opacity
    op = max(0.0, min(0.40, op))
    c = fx["center"]
    fade_in_st = max(0.0, c - 0.18)
    return (
        "format=gbrp,split[ssrc][sbase];"
        f"[ssrc]scale=iw/2:ih/2,gblur=sigma={sigma / 2:.2f},"
        f"scale={w}:{h}:flags=bilinear,format=yuva420p,"
        f"fade=t=in:st={fade_in_st:.3f}:d=0.18:alpha=1,"
        f"fade=t=out:st={c + 0.12:.3f}:d=0.30:alpha=1,"
        f"colorchannelmixer=aa={op:.3f}[sblur];"
        "[sbase][sblur]overlay=format=auto,format=yuv420p")


def _tmix_filter(motion_blur):
    """fix112: motion blur execution cap tmix<=2 frames.

    montage_10: tmix=frames=4 on 4/5 shots averages 4 frames =
    15fps-equivalent temporal smoothing at 60fps, the main
    "fpsが出てない" cause (duplicate ratio was only 2.1%).
    AI still chooses none/low/medium/strong; only the frame
    count mapping is capped, strength differs by weights."""
    return {"low": "tmix=frames=2:weights='3 1'",
            "medium": "tmix=frames=2:weights='2 1'",
            "strong": "tmix=frames=2:weights='1 1'"}.get(motion_blur)


def _cam_jump_filter(shot):
    """fix236: render window for AI camera-jump transitions.

    cut (default keyframe step): no filter at all -- the
    angle simply switches between adjacent frames.
    blur: short tmix window straddling the step.
    flash: short eq-brightness gaussian at the step.
    whip (explicit AI choice only): tmix over the
    continuous move, as fix229.  Outside these windows no
    blur is added (whole-shot tmix was the fps-feel
    killer, fix112).  Legacy records without transition
    but motion_blur=whip_window still render as whip."""
    records = ((shot.get("camera") or {})
               .get("camera_jumps") or {}).get("records") or []
    blur_windows = []
    flash_terms = []
    for r in records:
        if not isinstance(r, dict) or r.get("dropped"):
            continue
        transition = r.get("transition") or (
            "whip" if r.get("motion_blur") == "whip_window"
            else "cut")
        at = _safe_float(r.get("at_s"))
        if at is None:
            continue
        if transition == "whip":
            dur = max(0.15, min(
                0.5, _safe_float(r.get("duration_s"), 0.3)))
            blur_windows.append(
                f"between(t\\,{at:.3f}\\,{at + dur:.3f})")
        elif transition == "blur":
            dur = max(0.05, min(
                0.20, _safe_float(r.get("duration_s"), 0.12)))
            blur_windows.append(
                f"between(t\\,{max(0.0, at - dur / 2):.3f}\\,"
                f"{at + dur / 2:.3f})")
        elif transition == "flash":
            dur = max(0.05, min(
                0.20, _safe_float(r.get("duration_s"), 0.12)))
            width = max(0.02, dur / 3.0)
            flash_terms.append(
                f"0.300*exp(-pow((t-{at:.3f})/{width:.3f},2))")
        # cut: intentionally nothing
    parts = []
    if blur_windows:
        enable = "+".join(blur_windows)
        parts.append("tmix=frames=3:weights='1 2 1'"
                     f":enable='{enable}'")
    if flash_terms:
        parts.append("eq=brightness='"
                     + "+".join(flash_terms) + "':eval=frame")
    return ",".join(parts) if parts else None


# fix236: old name kept as an alias (other callers/branches).
_whip_blur_filter = _cam_jump_filter


def _shake_freq_rad(cfg):
    """fix112: shake angular freq cap.  cfg shake_frequency is
    rad/s (sin(t*freq)), default 55 = 8.8Hz, second path 100 =
    15.9Hz (DeepSeek read it as 100Hz).  Cap 40 rad/s = 6.4Hz
    (y axis x1.3 = 8.3Hz) so shake stops aliasing at 60fps."""
    return _clamp((cfg or {}).get("shake_frequency"),
                  0.0, 40.0, 40.0)


def _pulse_width_ms(period):
    """Half-max width of the fix118 pulse envelope (log)."""
    if not period or period <= 0:
        return None
    import math as _math
    # ((cos x+1)/2)^2=0.5 -> cos x=2*sqrt(0.5)-1
    return round(2 * _math.acos(2 * _math.sqrt(0.5) - 1)
                 / (2 * _math.pi) * period * 1000)


def measure_beat_sync(shots, beats, downbeats):
    """fix111: cut/kill beat alignment deltas (ms) for QA log.

    DeepSeek target: cut_beat_delta<=30ms, kill_downbeat<=40ms.
    Program measures only; AI decides placement (cut_on/kill_on).
    """
    def _delta(t, grid):
        if t is None or not grid:
            return None
        return round(min(abs(t - g) for g in grid) * 1000)
    cuts, kills = [], []
    for sh in shots or []:
        if not isinstance(sh, dict):
            continue
        d = _delta(_safe_float(sh.get("output_start")), beats)
        if d is not None:
            cuts.append(d)
        ko = _safe_float(sh.get("output_start"))
        # fix112: measure the executed pre-kill (plan_shots may
        # have snapped it to the downbeat), not the AI's raw ask.
        pre = _safe_float(sh.get("pre_kill_seconds"))
        if pre is None:
            pre = _safe_float((sh.get("ai_edit") or {}).get(
                "pre_kill_seconds")) if isinstance(
                sh.get("ai_edit"), dict) else None
        if ko is not None and pre is not None:
            d = _delta(ko + pre, downbeats or beats)
            if d is not None:
                kills.append(d)
    return {"cut_beat_delta_ms": cuts,
            "kill_downbeat_delta_ms": kills}


def _grade_filter_parts(cfg, beat_times, fps, in_label,
                        out_label="[vgraded]"):
    """fix113: final-grade filter chain as reusable parts so
    _xfade_chain can apply grading in the same encode
    (montage_11: xfade 102s + separate grading 142s per round,
    plus one extra generation of loss).  Returns (filters,
    out_label, bp); filters empty = nothing to apply."""
    cfg = _sanitize_cfg(cfg)
    fps = int(_clamp(fps, 1, 240, cfg["fps"]))
    w, h = cfg["resolution"]
    if cfg.get("ai_required") and not isinstance(
            cfg.get("ai_beat_pulse"), (int, float)):
        raise RuntimeError(
            "ai_beat_pulse（AI output_plan）が無いため最終"
            "グレーディングしません（演出判断はAI必須）")
    bp = _beat_params(beat_times or [],
                      cfg.get("ai_beat_pulse", 0.5))
    filters = []
    cur = in_label
    # fix156: bloom_opacity=0 (montage_34: AI bloom 0.0 on
    # every shot) still emitted the gbrp split/half-res
    # gblur/screen-blend graph over the full montage.
    # Opacity 0 blend is pixel-identical to no graph: skip.
    if cfg.get("bloom_enabled", True) and _clamp(
            cfg.get("bloom_opacity", 0.26), 0.0, 1.0,
            0.26) > 0.0:
        sigma = cfg.get("bloom_sigma", 18)
        opacity = cfg.get("bloom_opacity", 0.26)
        # fix105: blend screen must run in RGB (gbrp).  In yuv420p
        # it screens the U/V chroma planes too and the whole frame
        # goes purple (measured montage_7: mean B-G=+80; source
        # frame B-G=+23, gbrp bloom B-G=+26).
        filters.append(f"{cur}format=gbrp,split[base][bl_src]")
        # fix113: half-res blur branch (see per-shot bloom)
        filters.append(
            f"[bl_src]scale=iw/2:ih/2,gblur=sigma={sigma / 2},"
            f"scale={w}:{h}:flags=bilinear[bl_blur]")
        filters.append(
            f"[base][bl_blur]blend=all_mode=screen:"
            f"all_opacity={opacity},format=yuv420p[p1]")
        cur = "[p1]"
    if bp["brightness_expr"]:
        filters.append(
            f"{cur}eq=brightness='{bp['brightness_expr']}':"
            f"eval=frame[p2]")
        cur = "[p2]"
    if bp["zoom_breath_expr"] and cfg.get(
            "zoom_breath_enabled", True):
        # fix111: 2x supersample zoompan (pixel-snap judder fix)
        filters.append(
            f"{cur}" + _zoom_filter(
                bp['zoom_breath_expr'], "0", "0",
                w, h, fps, cfg) + "[p3]")
        cur = "[p3]"
    # fix163: cinema bars redrawn LAST, fixed 65px@1080.
    # Per-shot bars sit before bloom; final bloom screen-blend,
    # beat-pulse eq and zoom_breath zoompan all acted on the
    # bars afterwards (montage_40: edge luminance oscillated
    # with the beat, bar thickness scaled with zoom breath,
    # so the fixed bars looked like they were moving).
    _bar = _cinema_bar222(cfg=cfg)
    filters.append(
        f"{cur}drawbox=x=0:y=0:w=iw:h=ih*{_bar}:"
        "color=black:t=fill,"
        f"drawbox=x=0:y=ih*{1 - _bar}:w=iw:h=ih*{_bar}:"
        f"color=black:t=fill{out_label}")
    cur = out_label
    return filters, cur, bp


def _grade_final_video(in_video, out_video, cfg, beat_times,
                        fps, progress=print):
    cfg = _sanitize_cfg(cfg)
    progress = _wrap_progress(progress)
    fps = int(_clamp(fps, 1, 240, cfg["fps"]))
    # Chain (format=gbrp,split bloom in RGB, eq pulse, zoom
    # breath) is built by _grade_filter_parts; fix105 purple
    # guard lives there.
    filters, cur, bp = _grade_filter_parts(
        cfg, beat_times, fps, "[0:v]")
    has_audio = _has_audio(in_video)
    same = _is_same_path(in_video, out_video)
    if not filters:
        progress("  [GRADE] nothing applied")
        if same:
            return
        try:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(in_video),
                  "-map", "0:v:0", "-map", "0:a?",
                  "-c", "copy", str(out_video)])
        except Exception as _exc:
            _except_log("grade_copy_fallback", _exc, progress)
            shutil.copyfile(str(in_video), str(out_video))
        return
    fc = ";".join(filters)
    # 入力=出力だと ffmpeg が入力を切り捨てるため一時ファイル経由
    dest = out_video
    tmp_dest = None
    if same:
        fd, tmp_dest = tempfile.mkstemp(
            prefix="montage-grade-", suffix=".mp4",
            dir=str(Path(str(out_video)).parent))
        os.close(fd)
        dest = tmp_dest
    try:
        with _fc_args(fc) as fc_args:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   "-i", str(in_video), *fc_args, "-map", cur]
            if has_audio:
                cmd += ["-map", "0:a?", "-c:a", "copy"]
            cmd += _enc_args(final=True, cfg=cfg) + [
                    "-pix_fmt", "yuv420p",
                    str(dest)]
            _run(cmd)
        if tmp_dest:
            os.replace(tmp_dest, str(out_video))
            tmp_dest = None
    except Exception as exc:
        # グレーディングは演出。失敗しても映像自体は捨てない。
        progress(f"  [WARN] grading failed, using ungraded: {exc}")
        if tmp_dest:
            try:
                os.unlink(tmp_dest)
            except OSError:
                pass
            tmp_dest = None
        if same:
            return
        try:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(in_video),
                  "-map", "0:v:0", "-map", "0:a?",
                  "-c", "copy", str(out_video)])
        except Exception as _exc:
            _except_log("grade_ungraded_copy_fallback",
                        _exc, progress)
            shutil.copyfile(str(in_video), str(out_video))
        return
    progress(
        f"  [GRADE] bloom={cfg.get('bloom_enabled', True)}, "
        f"pulse={bool(bp['brightness_expr'])}, "
        f"breath={bool(bp['zoom_breath_expr'])}, "
        f"period={bp['period']}")



def _effective_kill_effect(shot):
    """fix121: techniques named by the AI execute first.

    Old ai_kill_effect coexists as fallback (Aimin: old may stay,
    new must actually work).  Returns (effect, source_technique).
    """
    try:
        from .ai_director import TECHNIQUE_KILL_EFFECT
    except Exception as _exc:
        _except_log("kill_effect_map_import", _exc,
                    once=True)
        TECHNIQUE_KILL_EFFECT = {}
    for t in shot.get("ai_techniques") or []:
        if t in TECHNIQUE_KILL_EFFECT:
            return TECHNIQUE_KILL_EFFECT[t], t
    return shot.get("ai_kill_effect"), None


# --- fix130: render-side execution of the expanded catalog ---
# AI decides presentation; the program only executes plus the
# safety clamps below (kill-effect cap 2, blur-layer budget 2,
# bloom+glow+aura opacity cap 0.18, shake amplitude sum cap
# 1.5).  Old ids/fields coexist and keep working unchanged.
_FIX130_SHAKE_TECHNIQUES = (
    "shake_translate_x", "shake_translate_y",
    "shake_rotate_snap", "shake_sway", "shake_bass_pulse",
)
_FIX130_FX_TECHNIQUES = (
    "fx_rgb_split", "fx_anamorphic_streak", "fx_halation",
    "col_duotone", "col_split_tone", "fx_zoom_blur_center",
    "fx_silhouette_glow", "fx_afterimage", "fx_shockwave",
    "fx_particle_burst",
)
# New kill-effect names a director-side mapping may produce,
# back to the technique fragment that executes them.
_FIX130_EFFECT_TECHNIQUE = {
    "rgb_split": "fx_rgb_split",
    "anamorphic_streak": "fx_anamorphic_streak",
    "halation": "fx_halation",
    "duotone": "col_duotone",
    "split_tone": "col_split_tone",
    "zoom_blur_center": "fx_zoom_blur_center",
    "zoom_blur": "fx_zoom_blur_center",
    "silhouette_glow": "fx_silhouette_glow",
    "shockwave": "fx_shockwave",
    "particle_burst": "fx_particle_burst",
}
_VALID_KILL_EFFECTS_130 = (
    "flash", "ca_pulse", "bloom_burst", "zoom_punch",
    "lens_barrel", "lens_pincushion", "edge_pop",
    "monochrome_flash", "color_invert", "light_streak",
    "afterimage", "radial_blur", "perspective_tilt",
    "rotate_tilt", "none",
) + tuple(_FIX130_EFFECT_TECHNIQUE) + _FIX130_FX_TECHNIQUES
_FIX130_LOG_SEEN = set()


def _log_once_130(key, msg):
    if key in _FIX130_LOG_SEEN:
        return
    _FIX130_LOG_SEEN.add(key)
    _safe_print(msg, flush=True)


def _effective_kill_effects(shot):
    """fix130: up to 2 mapped kill effects actually execute.

    Returns [(effect, source_technique_or_None), ...] in
    technique order.  Uses ai_director.effective_kill_effects
    (techniques, declared) when available; falls back to the
    local TECHNIQUE_KILL_EFFECT scan (same contract) so render
    never depends on director version.  Safety clamp: distinct
    effects, max 2, whatever the director returned."""
    shot = shot if isinstance(shot, dict) else {}
    techs = list(shot.get("ai_techniques") or [])
    declared = shot.get("ai_kill_effect")
    try:
        from .ai_director import TECHNIQUE_KILL_EFFECT
    except Exception as _exc:
        _except_log("kill_effects_map_import", _exc,
                    once=True)
        TECHNIQUE_KILL_EFFECT = {}
    names = None
    try:
        from .ai_director import effective_kill_effects
        names = list(effective_kill_effects(techs, declared)
                     or [])
    except Exception as _exc:
        _except_log("effective_kill_effects_failed", _exc,
                    once=True)
        names = None
    if names is None:
        names = []
        for t in techs:
            eff = TECHNIQUE_KILL_EFFECT.get(t)
            if eff and eff not in names:
                names.append(eff)
        if not names and declared:
            names = [declared]
    elif not names and declared:
        names = [declared]
    out, used = [], set()
    for eff in names:
        if not eff or eff in [e for e, _ in out]:
            continue
        if len(out) >= 2:
            _log_once_130(
                ("ke-cap", shot.get("shot_id"), tuple(names)),
                f"  [KILL-EFFECT] {shot.get('shot_id')} "
                f"safety cap 2: dropped {names[2:]}")
            break
        src = None
        for t in techs:
            if t in used:
                continue
            if TECHNIQUE_KILL_EFFECT.get(t) == eff or t == eff:
                src = t
                used.add(t)
                break
        out.append((eff, src))
    return out


def _log_kill_effects_130(shot, effs):
    _log_once_130(
        ("ke", shot.get("shot_id"),
         tuple(e for e, _ in effs),
         shot.get("ai_kill_effect")),
        f"  [KILL-EFFECT] {shot.get('shot_id')} "
        f"declared={shot.get('ai_kill_effect')} "
        f"effective={[e for e, _ in effs]}")


def _target_center_norm(shot):
    """Target centre as normalised (x, y) when shot data has
    it (target_focus/hero/victim coords in any of the shapes
    directors have used); frame centre otherwise.  The camera
    tracks the target, so centre is the honest fallback."""
    shot = shot if isinstance(shot, dict) else {}

    def _xy(obj):
        if isinstance(obj, dict):
            x = _safe_float(obj.get("x", obj.get("cx")))
            y = _safe_float(obj.get("y", obj.get("cy")))
            if x is not None and y is not None:
                return x, y
        if isinstance(obj, (list, tuple)) and len(obj) >= 2:
            x, y = _safe_float(obj[0]), _safe_float(obj[1])
            if x is not None and y is not None:
                return x, y
        return None

    for key in ("target_focus", "ai_target_focus",
                "target_pos", "hero_pos", "victim_pos",
                "hero", "victim", "target"):
        got = _xy(shot.get(key))
        if got:
            x, y = got
            # values >1.5 are pixels of an unknown canvas;
            # only normalised coords are trustworthy here
            if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
                return x, y
    x = _safe_float(shot.get("target_x",
                             shot.get("hero_x")))
    y = _safe_float(shot.get("target_y",
                             shot.get("hero_y")))
    if x is not None and y is not None \
            and 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
        return x, y
    return 0.5, 0.52


def _target_roi(shot, w, h, frac_w=0.30, frac_h=0.52):
    """Even-sized character ROI centred on the target."""
    cx, cy = _target_center_norm(shot)
    rw = max(32, int(w * frac_w) // 2 * 2)
    rh = max(32, int(h * frac_h) // 2 * 2)
    x = int(round(cx * w - rw / 2)) // 2 * 2
    y = int(round(cy * h - rh / 2)) // 2 * 2
    return (max(0, min(w - rw, x)), max(0, min(h - rh, y)),
            rw, rh)


# Blur-ish layers that can stack in the kill window, weakest
# first (execution safety cap: max 2 simultaneous; the AI
# kill effect itself is never dropped before a weaker extra).
_BLUR_LAYER_STRENGTH = {
    "tech:fx_soft_focus": 1,
    "tech:fx_freeze_frame": 2,
    "tech:fx_directional_blur": 3,
    "tech:fx_depth_blur": 4,
    "tech:fx_speed_lines": 5,
    "motion_blur": 6,
    "tech:fx_afterimage": 7,
    "kill:afterimage": 8,
    "tech:fx_zoom_blur_center": 9,
    "kill:zoom_blur_center": 10,
    "kill:zoom_blur": 10,
    "kill:radial_blur": 11,
}


def _blur_layers(shot, effs, include_motion_blur=True):
    layers = []
    for eff, _src in effs or []:
        key = f"kill:{eff}"
        if key in _BLUR_LAYER_STRENGTH:
            layers.append(key)
    if include_motion_blur and shot.get("ai_motion_blur") \
            in ("low", "medium", "strong"):
        layers.append("motion_blur")
    for t in shot.get("ai_techniques") or []:
        key = f"tech:{t}"
        if key in _BLUR_LAYER_STRENGTH \
                and key not in layers:
            # a technique already executing as the kill
            # effect is one layer, not two
            if t in [s for _e, s in (effs or []) if s]:
                continue
            layers.append(key)
    return layers


def _blur_budget_dropped(shot, effs,
                         include_motion_blur=True):
    """fix130 blur-layer budget: max 2 in the kill window.

    Returns the set of dropped layer keys; weakest extras go
    first, kill-effect layers last.  Logged, never silent."""
    layers = _blur_layers(shot, effs, include_motion_blur)
    dropped = set()
    kept = list(layers)
    while len(kept) > 2:
        extra = [k for k in kept
                 if not k.startswith("kill:")]
        pool = extra or kept
        weakest = min(
            pool, key=lambda k: _BLUR_LAYER_STRENGTH.get(k, 5))
        kept.remove(weakest)
        dropped.add(weakest)
    if dropped:
        _log_once_130(
            ("blur", shot.get("shot_id"), tuple(sorted(dropped))),
            f"  [BLUR-BUDGET] {shot.get('shot_id')} "
            f"dropped={sorted(dropped)} kept={kept} (cap 2)")
    return dropped


def _glow_opacity_budget(shot, kill_rel=None, cfg=None,
                         bloom_default=0.0):
    """fix130: bloom+glow+aura total opacity cap 0.18.

    Proportional scale-down of all three when the sum exceeds
    the cap (execution safety; which effects fire is still
    the AI's choice).  Returns dict with scaled values."""
    shot = shot if isinstance(shot, dict) else {}
    bloom = _clamp(shot.get("ai_bloom_opacity"), 0.0,
                   BLOOM_RENDER_CAP, bloom_default)
    if shot.get("ai_bloom_opacity") is None:
        bloom = _clamp(bloom_default, 0.0,
                       BLOOM_RENDER_CAP, 0.0)
    glow = 0.0
    kr = kill_rel
    if kr is None:
        kr = _safe_float(shot.get("pre_kill_seconds"), 3.0)
    fx = _skillshot_fx(shot, kr, cfg=cfg or {})
    if fx:
        glow = float(fx["glow_opacity"])
    aura = 0.38 if "fx_skill_aura" in (
        shot.get("ai_techniques") or []) else 0.0
    total = bloom + glow + aura
    scale = 1.0
    if total > 0.18:
        scale = 0.18 / total
        _log_once_130(
            ("opacity", shot.get("shot_id"),
             round(bloom, 3), round(glow, 3), round(aura, 3)),
            f"  [OPACITY-BUDGET] {shot.get('shot_id')} "
            f"bloom={bloom:.3f} glow={glow:.3f} "
            f"aura={aura:.3f} total={total:.3f} "
            f"cap=0.18 scale={scale:.3f}")
    return {"bloom": round(bloom * scale, 4),
            "glow": round(glow * scale, 4),
            "aura": round(aura * scale, 4),
            "total_before": round(total, 4),
            "scale": round(scale, 4)}


def _log_unknown_techniques(shot):
    """fix130: technique ids reaching render that nothing
    executes (not in the director catalog, not a render id)
    are logged, never silently ignored.  cam_*/tr_*/spd_*/
    aud_* label ids in the catalog execute in filming /
    transition / speed / audio stages, so they are known."""
    techs = list(shot.get("ai_techniques") or [])
    if not techs:
        return []
    known = set(_FIX130_SHAKE_TECHNIQUES) \
        | set(_FIX130_FX_TECHNIQUES) \
        | set(_FIX130_CAM_TECHNIQUES)
    try:
        from . import ai_director as _ad
        known |= set(getattr(_ad, "VALID_TECHNIQUES", ()) or ())
        known |= set(getattr(
            _ad, "TECHNIQUE_KILL_EFFECT", {}) or {})
    except Exception as _exc:
        _except_log("unknown_technique_catalog_import",
                    _exc, once=True)
    unknown = [t for t in techs if t not in known]
    if unknown:
        _log_once_130(
            ("unknown", shot.get("shot_id"), tuple(unknown)),
            f"  [TECHNIQUE] {shot.get('shot_id')} "
            f"unknown={unknown}")
    return unknown



# fix127: character-ROI / skill-emphasis technique execution.
# The camera tracks the target, so the character sits near
# frame centre; ROI effects crop that region only (Aimin:
# mosaic is around the character, never the whole frame).
_FIX127_VIDEO_TECHNIQUES = (
    "fx_mosaic_character", "fx_pixel_dissolve",
    "fx_skill_aura", "fx_skill_outline",
    "fx_skill_color_wash", "fx_background_desat",
    "fx_depth_blur", "fx_skill_impact_ring",
    "fx_speed_lines", "fx_chromatic_burst",
    "fx_impact_frame", "fx_pre_skill_darken",
    "fx_target_lock_reticle", "fx_skill_release",
    "fx_ground_ripple",
)
# fx_skill_push / fx_skill_anticipation_zoom execute in
# _build_zoom_expr; fx_skill_slow / fx_time_dilation in the
# speed-ramp segments (ai_director); aud_skill_* in the BGM
# mix (_skill_audio_events / _skill_audio_volume_filter).
_RETICLE_COLORS = {
    "gold": "0xFFD700", "violet": "0xB26BFF",
    "cyan": "0x35E0FF", "orange": "0xFF8C35",
    "red": "0xFF4545",
}


def _skill_center(shot, kill_rel, cfg=None):
    """Skill-cast centre (shot-local seconds) for fix127.

    Reuses the fix125 pulse timing (measured cast time /
    kill-1.5s approx / AI beat index / beat snap) even when
    the AI emphasis is low: the AI naming a skill technique
    is itself the decision to emphasise the cast."""
    probe = dict(shot or {})
    if _safe_float(probe.get("ai_skillshot_emphasis")) is None:
        probe["ai_skillshot_emphasis"] = 0.6
    if probe.get("ai_skillshot_timing") not in (
            "pre_kill", "kill", "post_kill"):
        probe["ai_skillshot_timing"] = "pre_kill"
    pulse = _skillshot_pulse(probe, kill_rel, cfg=cfg or {})
    if pulse is not None:
        return pulse[0]
    return max(0.0, _safe_float(kill_rel, 0.0) - 1.5)


def _alpha_window(center, opacity, fade_in=0.18, hold=0.12,
                  fade_out=0.30):
    """Alpha envelope filters (>=100ms fades, no on/off step;
    a hard step is the flicker shape fix118/119 removed)."""
    st = max(0.0, center - fade_in)
    return (f"format=yuva420p,"
            f"fade=t=in:st={st:.3f}:d={fade_in:.3f}:alpha=1,"
            f"fade=t=out:st={center + hold:.3f}:"
            f"d={fade_out:.3f}:alpha=1,"
            f"colorchannelmixer=aa={opacity:.3f}")


def _feather_alpha(rw, rh, feather=40):
    """fix194: spatial feather for ROI overlays.

    montage_44 centre square: fx_skill_color_wash /
    fx_background_desat composited a hard rectangle
    (x595 y216 w730 h670, opacity 0.60/0.55) with no
    spatial falloff; saturation step +0.048 at the edge.
    Alpha ramps 0->255 over `feather` px from each edge
    (geq, static expression = same mask every frame, no
    flicker).  AI technique choice is unchanged; only
    the execution edge is softened.
    """
    f = max(1, int(feather))
    return (f"format=yuva420p,geq="
            f"lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':"
            f"a='255*clip(min(min(X,{rw - 1}-X),"
            f"min(Y,{rh - 1}-Y))/{f},0,1)'")



def _roi_graph(tag, roi, branch, center, opacity,
               fade_in=0.18, hold=0.12, fade_out=0.30,
               feather=40):
    """Crop the character ROI, run branch filters on it and
    alpha-overlay it back at the same position.
    fix194: feather>0 softens the rectangle edge.
    fix212: default feather=40 for every ROI technique
    (montage_50 square frame centre-back; fix194 only
    covered color_wash/background_desat).  AI technique
    choice unchanged; only the execution edge softens.
    drawbox reticle/shockwave are intended shapes and
    stay as designed (keep/remove is Aimin's call)."""
    x, y, rw, rh = roi
    _feather = (f"{_feather_alpha(rw, rh, feather)},"
                if feather else "")
    return (
        f"split[{tag}base][{tag}roi];"
        f"[{tag}roi]crop={rw}:{rh}:{x}:{y},{branch},"
        f"{_feather}"
        f"{_alpha_window(center, opacity, fade_in, hold, fade_out)}"
        f"[{tag}fx];"
        f"[{tag}base][{tag}fx]overlay={x}:{y}:format=auto,"
        f"format=yuv420p")


def _selective_graph(tag, roi, bg_branch, center, opacity,
                     fade_in=0.25, hold=0.35, fade_out=0.40,
                     feather=40):
    """Background treated, character ROI kept original, the
    composite crossfaded over the untouched frame so the
    effect window has no step at either end."""
    x, y, rw, rh = roi
    _feather = (f",{_feather_alpha(rw, rh, feather)}"
                if feather else "")
    return (
        f"split=3[{tag}orig][{tag}bg][{tag}roi];"
        f"[{tag}bg]{bg_branch}[{tag}bgt];"
        f"[{tag}roi]crop={rw}:{rh}:{x}:{y}{_feather}[{tag}fg];"
        f"[{tag}bgt][{tag}fg]overlay={x}:{y}:format=auto"
        f"[{tag}comp];"
        f"[{tag}comp]"
        f"{_alpha_window(center, opacity, fade_in, hold, fade_out)}"
        f"[{tag}compa];"
        f"[{tag}orig][{tag}compa]overlay=format=auto,"
        f"format=yuv420p")


def _technique127_filters(shot, kill_rel, cfg=None,
                          w=1920, h=1080, exclude=(),
                          opacity_budget=None):
    """fix127 video techniques -> ffmpeg filter strings.

    One graph per named technique, in AI order; labels are
    unique per technique so several can chain in one shot.
    Skill-timed effects centre on _skill_center, kill-timed
    ones on kill_rel.  Amplitudes are execution constants
    (safety caps); whether/when is the AI's choice."""
    tech = [t for t in (shot.get("ai_techniques") or [])
            if t in _FIX127_VIDEO_TECHNIQUES
            and t not in (exclude or ())]
    if not tech:
        return []
    w = max(64, int(w or 1920))
    h = max(64, int(h or 1080))
    kill_rel = _safe_float(kill_rel, 0.0)
    center = _skill_center(shot, kill_rel, cfg=cfg)
    # Character ROI: centre column, slightly low (camera
    # tracking keeps the target there).  Even sizes for
    # yuv420 chroma.
    rw = max(32, int(w * 0.24) // 2 * 2)
    rh = max(32, int(h * 0.44) // 2 * 2)
    roi = ((w - rw) // 2, min(h - rh, int(h * 0.30)), rw, rh)
    aw = max(32, int(w * 0.38) // 2 * 2)
    ah = max(32, int(h * 0.62) // 2 * 2)
    aura_roi = ((w - aw) // 2, min(h - ah, int(h * 0.20)),
                aw, ah)
    color = shot.get("ai_skillshot_color")
    if color not in _SKILLSHOT_WASH:
        color = "cyan"
    out = []
    for i, t in enumerate(tech):
        tag = f"q127{chr(97 + i)}"
        if t == "fx_mosaic_character":
            # Character surroundings ONLY (Aimin 2026-12-20);
            # no count cap anywhere -- AI judgment.
            out.append(_roi_graph(
                tag, roi, "pixelize=w=20:h=20:mode=avg",
                kill_rel, 1.0, fade_in=0.10, hold=0.15,
                fade_out=0.20))
        elif t == "fx_pixel_dissolve":
            out.append(_roi_graph(
                tag, roi,
                f"scale={max(8, rw // 14)}:{max(8, rh // 14)}"
                f":flags=neighbor,scale={rw}:{rh}"
                f":flags=neighbor",
                center, 0.9, fade_in=0.30, hold=0.10,
                fade_out=0.45))
        elif t == "fx_skill_aura":
            # fix130: aura shares the 0.18 bloom+glow+aura
            # opacity budget (proportional scale-down)
            _budget = opacity_budget or _glow_opacity_budget(
                shot, kill_rel, cfg=cfg)
            out.append(_roi_graph(
                tag, aura_roi,
                "gblur=sigma=18,eq=saturation=1.45"
                ":brightness=0.06",
                center, _budget["aura"]))
        elif t == "fx_skill_outline":
            out.append(_roi_graph(
                tag, roi,
                "edgedetect=mode=colormix:low=0.08:high=0.28,"
                "eq=saturation=1.60:brightness=0.05",
                center, 0.65))
        elif t == "fx_skill_color_wash":
            r, g, b = _SKILLSHOT_WASH[color]
            out.append(_roi_graph(
                tag, aura_roi,
                f"colorbalance=rs={r * 1.6:.3f}:"
                f"gs={g * 1.6:.3f}:bs={b * 1.6:.3f}:"
                f"rh={r:.3f}:gh={g:.3f}:bh={b:.3f}",
                center, 0.60, feather=40))
        elif t == "fx_background_desat":
            # fix140: larger ROI + gentler + lower opacity
            # so no rectangle patch edge remains.
            out.append(_selective_graph(
                tag, aura_roi, "hue=s=0.45,eq=contrast=1.02",
                center, 0.55, feather=40))
        elif t == "fx_depth_blur":
            out.append(_selective_graph(
                tag, roi, "gblur=sigma=9", center, 1.0))
        elif t == "fx_skill_impact_ring":
            # Expanding ring from the character centre at
            # the skill centre; size is a per-frame expr.
            u = f"clip((t-{center:.3f})/0.28,0,1)"
            out.append(
                f"drawbox=x='iw/2-(60+{int(w * 0.42)}*{u})/2'"
                f":y='ih*0.52-(44+{int(h * 0.42)}*{u})/2'"
                f":w='60+{int(w * 0.42)}*{u}'"
                f":h='44+{int(h * 0.42)}*{u}'"
                f":color={_RETICLE_COLORS[color]}@0.75:t=4"
                f":enable='between(t,{center:.3f},"
                f"{center + 0.28:.3f})'")
        elif t == "fx_speed_lines":
            out.append(_selective_graph(
                tag, roi, "gblur=sigma=22:sigmaV=2",
                center, 0.9, fade_in=0.15, hold=0.10,
                fade_out=0.25))
        elif t == "fx_chromatic_burst":
            out.append(
                f"rgbashift=rh=8:bh=-8:"
                f"enable='lt(abs(t-{center:.3f}),0.18)'")
        elif t == "fx_impact_frame":
            # High-contrast inverted flash at the kill, but
            # with >=60ms alpha fades (never a 1-frame step;
            # consecutive use is gated in ai_director).
            out.append(
                f"split[{tag}base][{tag}src];"
                f"[{tag}src]negate,eq=contrast=1.45,"
                f"{_alpha_window(kill_rel, 0.85, 0.06, 0.02, 0.12)}"
                f"[{tag}fx];"
                f"[{tag}base][{tag}fx]overlay=format=auto,"
                f"format=yuv420p")
        elif t == "fx_pre_skill_darken":
            c0 = max(0.0, center - 0.30)
            out.append(
                f"eq=brightness='-0.12*exp(-pow("
                f"(t-{c0:.3f})/0.25,2))'"
                f":saturation='1-0.25*exp(-pow("
                f"(t-{c0:.3f})/0.25,2))':eval=frame")
        elif t == "fx_target_lock_reticle":
            x, y, rw2, rh2 = roi
            col = _RETICLE_COLORS[color]
            win = (f"enable='between(t,{max(0.0, center - 0.2):.3f},"
                   f"{kill_rel + 0.30:.3f})'")
            tick = max(14, rw2 // 6)
            out.append(
                f"drawbox=x={x}:y={y}:w={rw2}:h={rh2}"
                f":color={col}@0.55:t=2:{win},"
                f"drawbox=x={x}:y={y}:w={tick}:h=5"
                f":color={col}@0.9:t=fill:{win},"
                f"drawbox=x={x + rw2 - tick}:y={y}:w={tick}:h=5"
                f":color={col}@0.9:t=fill:{win},"
                f"drawbox=x={x}:y={y + rh2 - 5}:w={tick}:h=5"
                f":color={col}@0.9:t=fill:{win},"
                f"drawbox=x={x + rw2 - tick}:y={y + rh2 - 5}"
                f":w={tick}:h=5:color={col}@0.9:t=fill:{win}")
        elif t == "fx_skill_release":
            out.append(
                f"eq=brightness='0.10*exp(-pow("
                f"(t-{center:.3f})/0.18,2))'"
                f":contrast='1+0.16*exp(-pow("
                f"(t-{center:.3f})/0.18,2))'"
                f":saturation='1+0.20*exp(-pow("
                f"(t-{center:.3f})/0.18,2))':eval=frame")
        elif t == "fx_ground_ripple":
            gy = int(h * 0.55)
            ground = (0, gy, w - w % 2, h - gy - (h - gy) % 2)
            out.append(_roi_graph(
                tag, ground,
                "lenscorrection=cx=0.5:cy=0.5:k1=0.28"
                ":k2=0.28:i=bilinear",
                kill_rel, 0.85, fade_in=0.12, hold=0.08,
                fade_out=0.30))
    return out


def _skill_audio_events(shots):
    """fix127 aud_skill_duck / aud_skill_accent events.

    Returns [(output_time, kind), ...] from each shot's
    AI techniques: skill centre (output_start + cast approx)
    on the finished timeline.  Program only measures where
    the AI-placed shots land; it never adds an event."""
    events = []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        tech = shot.get("ai_techniques") or []
        kinds = [k for k in ("aud_skill_duck",
                             "aud_skill_accent") if k in tech]
        if not kinds:
            continue
        start = _safe_float(shot.get("output_start"))
        if start is None:
            continue
        pre = _safe_float(shot.get("pre_kill_seconds"))
        if pre is None:
            pre = _safe_float(shot.get("pre_duration"), 0.0)
        center = start + _skill_center(shot, pre)
        for kind in kinds:
            events.append((round(center, 3), kind))
    return events


def _skill_audio_volume_filter(cfg, base_vol):
    """fix161: fixed BGM volume, no duck/accent modulation.

    Aimin: do not lower/raise BGM in response to game or
    skill audio; simple fixed balance only.  AI skill-audio
    events stay recorded in the direction but are not
    executed as volume modulation."""
    return f"volume={base_vol}"

def _overlay_graph_130(tag, branch, center, opacity,
                       fade_in=0.10, hold=0.06, fade_out=0.20):
    """Treated copy alpha-faded over the untouched frame
    (kill-window envelope, no hard enable gate)."""
    return (
        f"split[{tag}base][{tag}src];"
        f"[{tag}src]{branch},"
        f"{_alpha_window(center, opacity, fade_in, hold, fade_out)}"
        f"[{tag}fx];"
        f"[{tag}base][{tag}fx]overlay=format=auto,"
        f"format=yuv420p")


def _radial_blur_graph(shot, kill_rel, w, h, tag="r130"):
    """fix130 real radial blur: periphery gblur sigma=2.0
    (+ slight radial lens stretch), character ROI at the
    target location stays sharp, alpha envelope over
    kill+-0.15s (100ms fades, no hard gate)."""
    cx, cy = _target_center_norm(shot)
    roi = _target_roi(shot, w, h)
    return _selective_graph(
        tag, roi,
        f"gblur=sigma=2.0,lenscorrection=cx={cx:.3f}"
        f":cy={cy:.3f}:k1=0.10:k2=0.10:i=bilinear",
        kill_rel - 0.05, 1.0,
        fade_in=0.10, hold=0.10, fade_out=0.10)


def _fx130_fragment(tid, shot, kill_rel, w, h, tag):
    """One fix130 fx/col technique -> ffmpeg graph that
    truly changes pixels, kill-window alpha envelope."""
    cx, cy = _target_center_norm(shot)
    if tid == "fx_rgb_split":
        return _overlay_graph_130(
            tag, "rgbashift=rh=6:gh=3:bh=-6:rv=2:bv=-2",
            kill_rel, 0.85, 0.08, 0.04, 0.16)
    if tid == "fx_anamorphic_streak":
        return _overlay_graph_130(
            tag,
            f"format=gbrp,scale=iw/2:ih/2,"
            f"gblur=sigma=18:sigmaV=1,"
            f"scale={w}:{h}:flags=bilinear,"
            f"eq=saturation=1.30:brightness=0.05",
            kill_rel, 0.30, 0.10, 0.08, 0.24)
    if tid == "fx_halation":
        return _overlay_graph_130(
            tag,
            "format=gbrp,gblur=sigma=14,"
            "colorbalance=rs=0.18:gs=0.05:bs=-0.12"
            ":rh=0.10:bh=-0.08,eq=brightness=0.04",
            kill_rel, 0.32, 0.10, 0.08, 0.26)
    if tid == "col_duotone":
        return _overlay_graph_130(
            tag,
            "hue=s=0.05,eq=contrast=1.08,"
            "colorbalance=rs=-0.10:gs=0.02:bs=0.14"
            ":rm=0.02:bm=0.05:rh=0.14:gh=0.05:bh=-0.10",
            kill_rel, 0.55, 0.25, 0.35, 0.40)
    if tid == "col_split_tone":
        return _overlay_graph_130(
            tag,
            "colorbalance=rs=-0.06:bs=0.10"
            ":rh=0.10:gh=0.03:bh=-0.07,eq=saturation=1.05",
            kill_rel, 0.60, 0.25, 0.35, 0.40)
    if tid == "fx_zoom_blur_center":
        # centre ROI sharp, periphery zoom-smeared + blurred
        roi = _target_roi(shot, w, h)
        zw = max(64, int(w * 1.08) // 2 * 2)
        zh = max(64, int(h * 1.08) // 2 * 2)
        return _selective_graph(
            tag, roi,
            f"scale={zw}:{zh}:flags=bilinear,"
            f"crop={w}:{h},gblur=sigma=3.0",
            kill_rel - 0.02, 1.0,
            fade_in=0.10, hold=0.06, fade_out=0.14)
    if tid == "fx_silhouette_glow":
        roi = _target_roi(shot, w, h, 0.42, 0.66)
        return _roi_graph(
            tag, roi,
            "edgedetect=mode=colormix:low=0.06:high=0.24,"
            "gblur=sigma=5,eq=saturation=1.50"
            ":brightness=0.08",
            kill_rel, 0.50, fade_in=0.10, hold=0.08,
            fade_out=0.24)
    if tid == "fx_afterimage":
        return _overlay_graph_130(
            tag, "tmix=frames=3:weights='1 2 1'",
            kill_rel, 0.80, 0.08, 0.10, 0.25)
    if tid == "fx_shockwave":
        # expanding ring from the target + radial distortion
        # pulse, alpha-faded (ring radius is a per-frame expr)
        u = f"clip((t-{kill_rel:.3f})/0.35,0,1)"
        ring = (
            f"drawbox=x='{cx * w:.0f}-(30+{int(w * 0.45)}*{u})/2'"
            f":y='{cy * h:.0f}-(24+{int(h * 0.45)}*{u})/2'"
            f":w='30+{int(w * 0.45)}*{u}'"
            f":h='24+{int(h * 0.45)}*{u}'"
            f":color=white@0.45:t=3"
            f":enable='between(t,{kill_rel:.3f},"
            f"{kill_rel + 0.35:.3f})'")
        return ring + "," + _overlay_graph_130(
            tag,
            f"lenscorrection=cx={cx:.3f}:cy={cy:.3f}"
            f":k1=-0.22:k2=-0.22:i=bilinear",
            kill_rel, 0.70, 0.06, 0.02, 0.30)
    if tid == "fx_particle_burst":
        # subtle sparkle around the character only: low
        # temporal noise softened by blur (never block noise,
        # never full frame), low alpha, short envelope
        roi = _target_roi(shot, w, h, 0.42, 0.66)
        return _roi_graph(
            tag, roi,
            "noise=alls=16:allf=t+u,gblur=sigma=1,"
            "eq=brightness=0.10:contrast=1.30",
            kill_rel, 0.22, fade_in=0.06, hold=0.02,
            fade_out=0.22)
    return None


# fix130 shake kinds: (freq Hz, envelope sigma s,
# amplitude by intensity).  Translate/sway amplitude is px,
# rotate_snap degrees, bass_pulse fractional zoom.
_SHAKE130_SPEC = {
    "shake_translate_x": (7.0, 0.15,
                          {"weak": 3.0, "medium": 7.0,
                           "strong": 12.0}),
    "shake_translate_y": (9.0, 0.15,
                          {"weak": 3.0, "medium": 7.0,
                           "strong": 12.0}),
    "shake_rotate_snap": (11.0, 0.11,
                          {"weak": 0.5, "medium": 1.0,
                           "strong": 1.5}),
    "shake_sway": (4.0, 0.32,
                   {"weak": 4.0, "medium": 8.0,
                    "strong": 14.0}),
    "shake_bass_pulse": (2.5, 0.40,
                         {"weak": 0.006, "medium": 0.012,
                          "strong": 0.020}),
}


def _shake_intensity(shot):
    val = shot.get("shake_intensity") \
        or shot.get("ai_shake_intensity")
    return val if val in ("weak", "medium", "strong") \
        else "medium"


def _shake130_filters(shot, kill_rel, w, h):
    """fix130 shake execution, 5 kinds x 3 intensities.

    Gaussian envelope around the kill (no on/off step);
    normalised amplitude sum capped at 1.5 proportionally.
    Old ai_shake amplitude + fx_directional_shake are
    untouched and coexist."""
    techs = [t for t in (shot.get("ai_techniques") or [])
             if t in _SHAKE130_SPEC]
    if not techs:
        return []
    intensity = _shake_intensity(shot)
    amps = {}
    for t in techs:
        _f, _s, by_intensity = _SHAKE130_SPEC[t]
        amps[t] = by_intensity[intensity]
    # normalised units: strong single shake = 1.0
    units = sum(amps[t] / _SHAKE130_SPEC[t][2]["strong"]
                for t in techs)
    scale = 1.0
    if units > 1.5:
        scale = 1.5 / units
        _log_once_130(
            ("shake", shot.get("shot_id"), tuple(techs),
             intensity),
            f"  [SHAKE-BUDGET] {shot.get('shot_id')} "
            f"amplitude sum={units:.2f} cap=1.5 "
            f"scale={scale:.3f}")
    out = []
    for t in techs:
        freq, sigma, _by = _SHAKE130_SPEC[t]
        amp = amps[t] * scale
        env = f"exp(-pow((t-{kill_rel:.3f})/{sigma:.2f},2))"
        osc = f"sin(2*PI*{freq:.1f}*(t-{kill_rel:.3f}))"
        if t in ("shake_translate_x", "shake_translate_y"):
            pad = max(16, int(amp + 8) // 2 * 2)
            pad_y = max(8, int(pad * h / max(1, w)) // 2 * 2)
            main = f"{amp:.2f}*{env}*{osc}"
            side = (f"{amp * 0.35:.2f}*{env}*"
                    f"sin(2*PI*{freq:.1f}*(t-{kill_rel:.3f})"
                    f"+1.3)")
            x_expr, y_expr = (main, side) \
                if t == "shake_translate_x" else (side, main)
            out.append(
                f"scale={w + 2 * pad}:{h + 2 * pad_y}"
                f":flags=bilinear,"
                f"crop={w}:{h}:x='{pad}+({x_expr})'"
                f":y='{pad_y}+({y_expr})',format=yuv420p")
        elif t == "shake_rotate_snap":
            pad = max(32, int(w * 0.03) // 2 * 2)
            pad_y = max(16, int(pad * h / max(1, w)) // 2 * 2)
            rad = amp * 3.14159265 / 180.0
            out.append(
                f"scale={w + 2 * pad}:{h + 2 * pad_y}"
                f":flags=bilinear,"
                f"rotate=angle='{rad:.5f}*{env}*{osc}'"
                f":ow=iw:oh=ih,"
                f"crop={w}:{h}:{pad}:{pad_y},format=yuv420p")
        elif t == "shake_sway":
            pad = max(24, int(amp + 16) // 2 * 2)
            pad_y = max(12, int(pad * h / max(1, w)) // 2 * 2)
            rad = amp * 0.06 * 3.14159265 / 180.0
            out.append(
                f"scale={w + 2 * pad}:{h + 2 * pad_y}"
                f":flags=bilinear,"
                f"rotate=angle='{rad:.5f}*{env}*{osc}'"
                f":ow=iw:oh=ih,"
                f"crop={w}:{h}"
                f":x='{pad}+{amp:.2f}*{env}*{osc}'"
                f":y='{pad_y}+{amp * 0.4:.2f}*{env}*"
                f"sin(2*PI*{freq:.1f}*(t-{kill_rel:.3f})"
                f"+0.9)',format=yuv420p")
        elif t == "shake_bass_pulse":
            zoom = (f"1.03*(1+{amp:.4f}*{env}*{osc})")
            out.append(
                f"scale=w='trunc(iw*{zoom}/2)*2'"
                f":h='trunc(ih*{zoom}/2)*2'"
                f":eval=frame:flags=bilinear,"
                f"crop={w}:{h}"
                f":x='(in_w-out_w)/2'"
                f":y='(in_h-out_h)/2+{amp * 300:.2f}*{env}"
                f"*{osc}',format=yuv420p")
    return out


def _kill_effect_filters(effs, shot, kill_rel, w, h, cfg=None,
                         dropped=(), opacity_budget=None):
    """fix130: execute every effective kill effect (max 2).

    Bright family / ca_pulse / monochrome_flash /
    color_invert / zoom_punch / none are integrated in the
    render paths (eq terms, final graph) and skipped here;
    everything else gets its own graph, in AI order."""
    out = []
    kw = f"enable='lt(abs(t-{kill_rel:.3f}),0.25)'"
    for i, (eff, _src) in enumerate(effs or []):
        tag = f"k130{i}"
        if eff in (None, "flash", "bloom_burst", "ca_pulse",
                   "monochrome_flash", "color_invert",
                   "zoom_punch", "none"):
            continue
        if f"kill:{eff}" in (dropped or ()):
            continue  # blur budget (logged there)
        if eff == "lens_barrel":
            out.append(
                f"lenscorrection=cx=0.5:cy=0.5:k1=-0.18"
                f":k2=-0.18:i=bilinear:{kw}")
        elif eff == "lens_pincushion":
            out.append(
                f"lenscorrection=cx=0.5:cy=0.5:k1=0.18"
                f":k2=0.18:i=bilinear:{kw}")
        elif eff == "edge_pop":
            out.append(
                "unsharp=luma_msize_x=5:luma_msize_y=5:"
                f"luma_amount=1.6:{kw}")
        elif eff == "afterimage":
            out.append(_overlay_graph_130(
                tag, "tmix=frames=3:weights='1 2 1'",
                kill_rel, 0.85, 0.08, 0.10, 0.25))
        elif eff == "radial_blur":
            out.append(_radial_blur_graph(
                shot, kill_rel, w, h, tag=tag))
        elif eff == "perspective_tilt":
            out.append(
                "perspective=x0=0:y0=0:x1=W:y1=H*0.06:"
                f"x2=0:y2=H:x3=W:y3=H*0.94:{kw}")
        elif eff == "rotate_tilt":
            out.append(f"rotate=angle=0.035:ow=iw:oh=ih:{kw}")
        elif eff == "light_streak":
            budget = opacity_budget or _glow_opacity_budget(
                shot, kill_rel, cfg=cfg,
                bloom_default=(cfg or {}).get(
                    "bloom_opacity", 0.26))
            out.append(
                "format=gbrp,split[lsrc][lbase];"
                "[lsrc]scale=iw/2:ih/2,"
                "gblur=sigma=2:sigmaV=15,"
                f"scale={w}:{h}:flags=bilinear[streak];"
                "[lbase][streak]blend=all_mode=screen:"
                f"all_opacity={budget['bloom']:.3f},"
                "format=yuv420p")
        elif eff in _FIX130_EFFECT_TECHNIQUE \
                or eff in _FIX130_FX_TECHNIQUES:
            frag = _fx130_fragment(
                _FIX130_EFFECT_TECHNIQUE.get(eff, eff),
                shot, kill_rel, w, h, tag)
            if frag:
                out.append(frag)
        else:
            _log_once_130(
                ("ke-unknown", shot.get("shot_id"), eff),
                f"  [KILL-EFFECT] {shot.get('shot_id')} "
                f"unknown={eff}")
    return out


# fix130 (Aimin 2026-12-21 + DeepSeek): kill-moment camera
# presentation is not only shake.  18 cam_* ids, chosen by
# the AI via shot.camera_kill_moment {primary_technique,
# secondary_technique, intensity, timing} (ai_techniques
# cam_* ids also execute, old fields coexist).
# Execution routes: editing-side ids (push_in/pull_back/
# hold/subject_size) execute here as crop/zoom post;
# filming-side ids (orbit/crane/tilt/fov/follow) belong to
# replay sequence keys -- render post-approximates them
# (pan/roll/lens) ONLY when filming did not already apply
# them (shot.camera_kill_moment_filmed), so no id is ever a
# silent label and nothing double-executes.
# Clamps: push-in rate <=35%/s, orbit <=2.1deg/s, smooth
# sigmoids/envelopes only (no hard gate, 8.3ms offset in
# filming untouched).  whip_pan/roll_snap not included.
_FIX130_CAM_TECHNIQUES = (
    "cam_push_in_fast", "cam_push_in_slow",
    "cam_push_in_after_kill", "cam_orbit_reverse",
    "cam_orbit_accel", "cam_hold_angle", "cam_crane_up",
    "cam_crane_down", "cam_tilt_up", "cam_tilt_down",
    "cam_pull_back_fast", "cam_pull_back_slow",
    "cam_hold_still", "cam_fov_narrow", "cam_fov_wide",
    "cam_follow_lead", "cam_follow_lag",
    "cam_subject_size",
)
# director-confirmed route split: filming ids are converted
# director-side to preset/pitch/distance/viewpoint/
# follow_offset; editing ids (push_in/pull_back/fov +
# shake) execute here.  Filming ids arriving via
# ai_camera_kill_moment are therefore NOT post-executed
# (no double execution); the same ids in ai_techniques
# still post-approximate so they never become labels.
_CAM130_FILMING = frozenset((
    "cam_crane_up", "cam_crane_down", "cam_orbit_reverse",
    "cam_orbit_accel", "cam_hold_angle", "cam_tilt_up",
    "cam_tilt_down", "cam_follow_lead", "cam_follow_lag",
    "cam_subject_size", "cam_hold_still",
))
# pre-final candidate ids -> final ids (robustness only)
_CAM130_ALIASES = {
    "cam_push_in_snap": "cam_push_in_fast",
    "cam_pull_back_reveal": "cam_pull_back_fast",
    "cam_fov_pulse": "cam_fov_wide",
    "cam_tilt_snap": "cam_tilt_up",
}


def _camera_kill_moment_entries(shot):
    """[(technique, intensity, timing, from_moment), ...]
    from camera_kill_moment primary/secondary plus any
    cam_* ids in ai_techniques (deduped, moment wins)."""
    entries, seen = [], set()
    moment = shot.get("ai_camera_kill_moment") \
        or shot.get("camera_kill_moment")
    if isinstance(moment, dict):
        intensity = moment.get("intensity")
        timing = moment.get("timing")
        for key in ("primary_technique",
                    "secondary_technique"):
            tid = _CAM130_ALIASES.get(
                moment.get(key), moment.get(key))
            if tid in _FIX130_CAM_TECHNIQUES \
                    and tid not in seen:
                seen.add(tid)
                entries.append((tid, intensity, timing, True))
    for raw in shot.get("ai_techniques") or []:
        tid = _CAM130_ALIASES.get(raw, raw)
        if tid in _FIX130_CAM_TECHNIQUES and tid not in seen:
            seen.add(tid)
            entries.append((tid, None, None, False))
    return entries


def _cam130_filters(shot, kill_rel, w, h):
    """Kill-moment camera techniques -> ffmpeg fragments."""
    entries = _camera_kill_moment_entries(shot)
    if not entries:
        return []
    cx, cy = _target_center_norm(shot)
    direction = -1.0 if shot.get("cam_direction") == "left" \
        else 1.0
    out = []

    def zoom_frag(zoom_expr):
        return (
            f"scale=w='trunc(iw*({zoom_expr})/2)*2'"
            f":h='trunc(ih*({zoom_expr})/2)*2'"
            f":eval=frame:flags=bilinear,"
            f"crop={w}:{h}:x='(in_w-out_w)*{cx:.3f}'"
            f":y='(in_h-out_h)*{cy:.3f}',format=yuv420p")

    def pan_frag(x_expr, y_expr, pad):
        pad_y = max(8, int(pad * h / max(1, w)) // 2 * 2)
        return (
            f"scale={w + 2 * pad}:{h + 2 * pad_y}"
            f":flags=bilinear,"
            f"crop={w}:{h}:x='{pad}+({x_expr})'"
            f":y='{pad_y}+({y_expr})',format=yuv420p")

    def rotate_frag(angle_expr):
        pad = max(32, int(w * 0.03) // 2 * 2)
        pad_y = max(16, int(pad * h / max(1, w)) // 2 * 2)
        return (
            f"scale={w + 2 * pad}:{h + 2 * pad_y}"
            f":flags=bilinear,"
            f"rotate=angle='{angle_expr}':ow=iw:oh=ih,"
            f"crop={w}:{h}:{pad}:{pad_y},format=yuv420p")

    def sig(center, width):
        return f"(1/(1+exp(-(t-{center:.3f})/{width:.3f})))"

    for i, (t, intensity, timing, from_moment) \
            in enumerate(entries):
        if from_moment and t in _CAM130_FILMING:
            # director converted it to filming parameters
            # (preset/pitch/distance/viewpoint/follow);
            # post-executing would double the move.  Hold
            # ids still suppress shake below via entries.
            if t not in ("cam_hold_still", "cam_hold_angle"):
                _log_once_130(
                    ("cam-route", shot.get("shot_id"), t),
                    f"  [CAMERA] {shot.get('shot_id')} {t} "
                    "route=filming (director-converted)")
                continue
        inten = intensity or shot.get("cam_intensity") \
            or _shake_intensity(shot)
        k = {"weak": 0.6, "medium": 1.0,
             "strong": 1.4}.get(inten, 1.0)
        center = kill_rel + {"before": -0.35, "at": 0.0,
                             "after": 0.35}.get(timing, 0.0)
        if t in ("cam_hold_still", "cam_hold_angle"):
            _log_once_130(
                ("cam-hold", shot.get("shot_id"), t),
                f"  [CAMERA] {shot.get('shot_id')} {t} "
                "(intentional stillness)")
            continue
        elif t == "cam_push_in_fast":
            # +14%*k over ~0.64s, max rate <=31%/s (cap 35)
            out.append(zoom_frag(
                f"1.02+{0.14 * k:.3f}*{sig(center, 0.16)}"))
        elif t == "cam_push_in_slow":
            out.append(zoom_frag(
                f"1.02+{0.10 * k:.3f}*{sig(center, 0.35)}"))
        elif t == "cam_push_in_after_kill":
            out.append(zoom_frag(
                f"1.02+{0.12 * k:.3f}"
                f"*{sig(kill_rel + 0.30, 0.18)}"))
        elif t == "cam_pull_back_fast":
            out.append(zoom_frag(
                f"1.02+{0.14 * k:.3f}"
                f"*(1-{sig(center, 0.16)})"))
        elif t == "cam_pull_back_slow":
            out.append(zoom_frag(
                f"1.02+{0.10 * k:.3f}"
                f"*(1-{sig(center, 0.35)})"))
        elif t == "cam_subject_size":
            # subject grows to a held size at the kill
            out.append(zoom_frag(
                f"1.02+{0.08 * k:.3f}*{sig(center, 0.22)}"))
        elif t in ("cam_orbit_reverse", "cam_orbit_accel"):
            # post approx of filming orbit; pan rate capped
            # ~1.5deg/s equivalent (limit 2.1)
            amp = max(12.0, w * 0.018 * k)
            pad = int(amp + 12) // 2 * 2
            sign = -direction if t == "cam_orbit_reverse" \
                else direction
            width = 0.35 if t == "cam_orbit_reverse" else 0.28
            out.append(pan_frag(
                f"{sign * amp:.1f}"
                f"*({sig(center, width)}-0.5)*2", "0", pad))
            out.append(rotate_frag(
                f"{sign * 0.016 * k:.4f}"
                f"*exp(-pow((t-{center:.3f})/0.50,2))"))
        elif t in ("cam_crane_up", "cam_crane_down",
                   "cam_tilt_up", "cam_tilt_down"):
            amp = max(12.0, h * 0.035 * k)
            pad = max(24, int((amp + 12) * w
                              / max(1, h)) // 2 * 2)
            sign = -1.0 if t.endswith("_up") else 1.0
            out.append(pan_frag(
                "0",
                f"{sign * amp:.1f}"
                f"*({sig(center, 0.24)}-0.5)*2", pad))
        elif t in ("cam_fov_narrow", "cam_fov_wide"):
            k1 = 0.16 if t == "cam_fov_narrow" else -0.20
            out.append(_overlay_graph_130(
                f"c130{i}",
                f"lenscorrection=cx={cx:.3f}:cy={cy:.3f}"
                f":k1={k1:.2f}:k2={k1:.2f}:i=bilinear",
                center, min(0.85, 0.65 * k),
                0.14, 0.12, 0.30))
            if t == "cam_fov_narrow":
                out.append(zoom_frag(
                    f"1.02+{0.05 * k:.3f}"
                    f"*{sig(center, 0.20)}"))
        elif t in ("cam_follow_lag", "cam_follow_lead"):
            amp = max(12.0, w * 0.016 * k)
            pad = int(amp + 12) // 2 * 2
            c2 = center + 0.18 if t == "cam_follow_lag" \
                else center - 0.20
            out.append(pan_frag(
                f"{direction * amp:.1f}"
                f"*({sig(c2, 0.14)}-0.5)*2", "0", pad))
    return out


def _technique_extra_filters(shot, kill_rel, cfg=None,
                             w=1920, h=1080, dropped=(),
                             opacity_budget=None):
    """fix121: execute new fx_/col_ technique ids that have no
    kill_effect equivalent, so selecting them changes pixels.

    fix130: also executes the new fx/col ids and shake kinds
    in both render paths (this helper is shared), applies
    the blur-layer budget drops, and logs unknown ids.
    Techniques already executing as an effective kill effect
    are not run twice."""
    _log_unknown_techniques(shot)
    dropped = set(dropped or ())
    eff_srcs = {s for _e, s in _effective_kill_effects(shot)
                if s}
    out = []
    kw = f"enable='lt(abs(t-{kill_rel:.3f}),0.35)'"
    for t in shot.get("ai_techniques") or []:
        if f"tech:{t}" in dropped:
            continue  # blur budget (logged there)
        if t in ("fx_skill_glow", "color_wash",
                 "col_color_wash"):
            continue  # fix125: _skillshot_fx executes these
        elif t == "fx_vignette":
            out.append("vignette=angle=0.55")
        elif t == "fx_sharpen_crisp":
            out.append(f"unsharp=luma_msize_x=3:luma_msize_y=3:luma_amount=1.2:{kw}")
        elif t == "fx_soft_focus":
            out.append(f"gblur=sigma=1.2:{kw}")
        elif t == "fx_shadow_lift":
            out.append("eq=brightness=0.04:contrast=0.96")
        elif t == "fx_directional_blur":
            out.append(f"gblur=sigma=6:sigmaV=1:{kw}")
        elif t == "fx_directional_shake":
            out.append(f"rotate=angle=0.02*sin(t*70):ow=iw:oh=ih:{kw}")
        elif t == "fx_freeze_frame":
            # fix145 colour bug: tmix with enable posterised
            # ~0.75s around the kill (montage_31 3.0-3.75s /
            # 43.75-44.5s, reproduced on m29).  Freeze is now a
            # still frame of the kill moment alpha-faded over
            # the untouched base (overlay+tpad clone); no tmix,
            # no enable-gated temporal filter.
            _fs = max(0.0, kill_rel - 0.35)
            _fe = kill_rel + 0.35
            out.append(
                f"split[frzbase][frzsrc];"
                f"[frzsrc]trim=start={kill_rel:.3f}"
                f":end={kill_rel + 1.0:.3f},"
                f"setpts=PTS-STARTPTS,select='eq(n,0)',"
                f"setpts=N/(60*TB),"
                f"tpad=stop_mode=clone:stop_duration=0.7,"
                f"setpts=PTS+{_fs:.3f}/TB,format=yuva420p,"
                f"fade=t=in:st={_fs:.3f}:d=0.10:alpha=1,"
                f"fade=t=out:st={max(_fs, _fe - 0.10):.3f}"
                f":d=0.10:alpha=1[frzfx];"
                f"[frzbase][frzfx]overlay=0:0:format=auto"
                f":enable='between(t,{_fs:.3f},{_fe:.3f})',"
                f"format=yuv420p")
        elif t == "col_teal_orange":
            out.append("colorbalance=rs=0.08:gs=-0.04:bs=-0.10:rh=-0.06:bh=0.10")
        elif t == "col_cool_blue":
            out.append("colorbalance=bs=0.12:bh=0.08:rs=-0.05")
        elif t == "col_magenta_tint":
            out.append("colorbalance=rs=0.10:bs=0.08:gs=-0.06")
        elif t == "col_noir":
            out.append("hue=s=0.25,eq=contrast=1.12")
        elif t == "col_bleach_bypass":
            out.append("hue=s=0.55,eq=contrast=1.15:brightness=0.02")
        elif t == "col_selective_saturation":
            out.append("hue=s=1.25")
        elif t == "col_low_saturation_aftermath":
            # fix131 aftermath: saturation 0.6, slight lift
            out.append("hue=s=0.60,eq=brightness=0.03:contrast=0.98")
    # fix130: new fx/col techniques (unless already running
    # as an effective kill effect or blur-budget dropped)
    for i, t in enumerate(shot.get("ai_techniques") or []):
        if t in _FIX130_FX_TECHNIQUES and t not in eff_srcs \
                and f"tech:{t}" not in dropped:
            frag = _fx130_fragment(
                t, shot, kill_rel, w, h, f"q130{i}")
            if frag:
                out.append(frag)
    # fix130: kill-moment camera techniques (not only
    # shake); cam_hold_still is intentional stillness and
    # suppresses shake techniques in render.
    out.extend(_cam130_filters(shot, kill_rel, w, h))
    if any(t in ("cam_hold_still", "cam_hold_angle")
           for t, _i, _tm, _m
           in _camera_kill_moment_entries(shot)) or \
            "cam_decisive_hold" in (
                shot.get("ai_techniques") or []):
        _log_once_130(
            ("cam-hold-shake", shot.get("shot_id")),
            f"  [CAMERA] {shot.get('shot_id')} "
            "hold suppresses shake techniques")
    else:
        # fix130: shake kinds (old ai_shake / directional
        # shake above coexist unchanged)
        out.extend(_shake130_filters(shot, kill_rel, w, h))
    # fix127: character-ROI / skill-emphasis techniques
    # execute in both render paths through here.
    _exclude127 = {k[5:] for k in dropped
                   if k.startswith("tech:")}
    out.extend(_technique127_filters(
        shot, kill_rel, cfg=cfg, w=w, h=h,
        exclude=_exclude127, opacity_budget=opacity_budget))
    return out


def _effect_peak_enabled(cfg):
    if os.environ.get("MONTAGE_EFFECT_PEAK") == "0":
        return False
    return bool((cfg or {}).get("effect_peak_enabled", True))


def _effect_peak_beat_info(shot, music, kill_rel,
                           pad_before=0.0):
    """Beat material for the AI (measurement only).

    fix182: also carry downbeats + the output-time base of
    candidate times so judge_shot can show each candidate's
    peak-to-downbeat offset in ms as AI material."""
    beats = [b for b in ((music or {}).get("beats") or [])
             if isinstance(b, (int, float))]
    downbeats = [b for b in
                 ((music or {}).get("downbeats") or [])
                 if isinstance(b, (int, float))] or beats
    out_start = _safe_float((shot or {}).get("output_start"),
                            0.0) or 0.0
    kill_out = out_start + float(kill_rel or 0.0)
    base = {"kill_output_s": round(kill_out, 3),
            "peak_base_output_s": round(
                out_start + float(pad_before or 0.0), 3),
            "downbeats": downbeats}
    if not beats:
        base["nearest_beat_delta_s"] = None
        return base
    nearest = min(beats, key=lambda b: abs(b - kill_out))
    base["nearest_beat_delta_s"] = round(
        nearest - kill_out, 3)
    return base


def _judge_effect_peak(shot, source_video, cfg, music,
                       progress, source_duration=None,
                       keep_alive=0):
    """fix164: detect + AI-judge one shot's effect peak.

    Runs after filming (before prerender) for 3D shots and
    before the render rounds for the rest.  Stores the full
    record on shot["effect_peak"] for direction.json.  Any
    failure is recorded explicitly; the shot then renders
    without emphasis (never a silent rule choice).
    """
    if not isinstance(shot, dict)             or shot.get("effect_peak") is not None:
        return
    if not _effect_peak_enabled(cfg):
        shot["effect_peak"] = {
            "candidates": [], "ai": None,
            "status": "disabled"}
        return
    # fix192: consecutive-timeout circuit breaker.  When the
    # VLM stops answering (montage_44 shots 007-012: six
    # straight 240s timeouts), paying the budget per shot
    # is pure wait; after 2 consecutive timeouts the rest
    # proceed without emphasis (logged, never error-stop).
    _cb = cfg.setdefault("_peak_timeout_streak", [0]) \
        if isinstance(cfg, dict) else [0]
    if _cb[0] >= 2 and os.environ.get(
            "MONTAGE_PEAK_CIRCUIT_BREAKER", "1") != "0":
        shot["effect_peak"] = {
            "candidates": [], "ai": None,
            "status": "ai_failed",
            "error": "circuit_breaker: 2 consecutive peak "
                     "judge timeouts, skipped to save wait"}
        progress(f"  [EFFECT_PEAK] {shot.get('shot_id')} "
                 "status=ai_failed error=circuit_breaker "
                 "(proceeding without emphasis)")
        return
    try:
        from . import effect_peak as _ep
    except Exception:
        import effect_peak as _ep  # type: ignore
    try:
        if not source_duration:
            _info = _probe_video_info(source_video) or {}
            source_duration = _info.get("duration") or 60.0
        ss, dur, kill_rel, pad_before, _total = \
            _prepare_shot_timing(shot, source_duration, cfg)
        _cfg = dict(cfg or {})
        _cfg.setdefault("ffmpeg", FFMPEG)
        _cfg.setdefault("vlm_model",
                        _cfg.get("vlm_model"))
        _cfg["ollama_url"] = _cfg.get("vlm_url")
        record = _ep.judge_shot(
            shot, source_video, ss, dur,
            kill_rel - pad_before, _cfg, progress=progress,
            beat_info=_effect_peak_beat_info(
                shot, music, kill_rel,
                pad_before=pad_before),
            keep_alive=keep_alive)
        if record.get("status") == "ai_failed" and \
                "timeout" in str(record.get("error") or "") \
                or "early-cut" in str(
                    record.get("error") or ""):
            _cb[0] += 1
        elif record.get("status") in (
                "ai_selected", "ai_none", "no_candidates"):
            _cb[0] = 0
        record["pad_before"] = round(pad_before, 3)
        record["segment_start"] = round(ss, 3)
        shot["effect_peak"] = record
        # fix165: execute the AI's speed coupling judgment
        # on the director's ramp (duration preserved inside
        # build_speed_segments; game audio follows via the
        # existing atempo segment path).
        _ai = record.get("ai") or {}
        if record.get("status") == "ai_selected" and \
                _ai.get("speed_mode") == "slow_into_peak":
            _cand = next(
                (c for c in record.get("candidates") or []
                 if c.get("peak_id") == _ai.get("peak_id")),
                None)
            if _cand:
                _existing = (shot.get("speed_ramp") or {}).get(
                    "segments")
                _segs, _info = _ep.build_speed_segments(
                    _existing, _total,
                    float(_cand["time"]) + pad_before, _ai)
                record["speed_curve"] = _info
                if _segs:
                    shot["speed_ramp_before_peak"] = \
                        shot.get("speed_ramp")
                    shot["speed_ramp"] = {"segments": _segs}
                    progress(
                        f"  [EFFECT_PEAK_SPEED] "
                        f"{shot.get('shot_id')} "
                        f"slow={_info['slow_speed']}x"
                        f"{_info['slow_window']} "
                        f"restore={_info['restore_speed']}x"
                        f"{_info['restore_window']} "
                        f"duration_delta="
                        f"{_info['duration_delta_s']}s "
                        f"peak_shift="
                        f"{_info['peak_output_shift_s']}s")
    except Exception as exc:
        shot["effect_peak"] = {
            "candidates": [], "ai": None,
            "status": "ai_failed",
            "error": f"{type(exc).__name__}: {exc}"}
        progress(f"  [EFFECT_PEAK] {shot.get('shot_id')} "
                 f"status=ai_failed error={exc}")


def _effect_peak_filters(shot):
    try:
        from . import effect_peak as _ep
    except Exception:
        try:
            import effect_peak as _ep  # type: ignore
        except Exception as _exc:
            _except_log("effect_peak_filters_import", _exc,
                        once=True)
            return []
    try:
        return _ep.emphasis_filters(shot)
    except Exception as _exc:
        _except_log("effect_peak_filters_failed", _exc,
                    once=True)
        return []


def _effect_peak_qa(shots, rendered_by_idx, cfg, progress):
    """fix164 post-render QA numbers per emphasised shot."""
    try:
        from . import effect_peak as _ep
    except Exception as _exc:
        _except_log("effect_peak_qa_import", _exc, once=True)
        return
    for i, shot in enumerate(shots):
        rec = (shot or {}).get("effect_peak") or {}
        if rec.get("status") != "ai_selected" \
                or i not in rendered_by_idx:
            continue
        ai = rec.get("ai") or {}
        cand = next((c for c in rec.get("candidates") or []
                     if c.get("peak_id") == ai.get("peak_id")),
                    None)
        if not cand:
            continue
        peak_src = float(cand["time"]) + float(
            rec.get("pad_before") or 0.0)
        segs = _ramp_segments(shot.get("speed_ramp") or {})
        peak_out = _ep.map_source_to_output(peak_src, segs)
        qa = _ep.measure_window_delta(
            rendered_by_idx[i][0], peak_out, ffmpeg=FFMPEG)
        rec["qa"] = qa
        progress(f"  [EFFECT_PEAK_QA] {shot.get('shot_id')} "
                 f"peak_out={peak_out:.3f}s qa={qa}")



def _render_shot_base(shot, source_video, cfg, out_path,
                      fps, source_duration, has_audio,
                      ramp=None, target_dur=None):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    fps = int(_clamp(fps, 1, 240, cfg["fps"]))
    w, h = cfg["resolution"]
    # fix222: per-shot AI cinema_bar_fraction reflected
    # (default 65px@1080 when absent).
    bar = _cinema_bar222(shot, cfg)
    ss, dur, kill_rel, pad_before, total_dur = \
        _prepare_shot_timing(shot, source_duration, cfg)
    # fix125: the measured scale winner now drives the main
    # per-shot path too (was xfade normalisation only, which
    # same-size clips skip).  GPU: NVDEC frames stay on GPU
    # through scale_cuda, one hwdownload, then CPU filters.
    _force_cpu = bool(cfg.get("_force_cpu_render"))
    _scale_gpu = not _force_cpu \
        and _bench_block_choice()["scale"] == "gpu" \
        and _gpu_state()["nvenc"]
    filters = []
    if _scale_gpu:
        filters += [
            f"scale_cuda={w}:{h}:"
            "force_original_aspect_ratio=decrease:"
            "interp_algo=lanczos:force_divisible_by=2",
            "hwdownload,format=nv12",
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
        ]
    else:
        filters += [
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos"
            ":force_divisible_by=2",
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
        ]
    if pad_before > 0.1:
        filters.append(
            f"tpad=start_duration={pad_before:.3f}:"
            "start_mode=clone")
    # fix105/fix110: colour is the AI's call.  Only the AI-chosen
    # cube LUT (regenerated neutral-safe in fix110) plus AI
    # saturation/contrast.  No program tint/colorbalance layer.
    if cfg.get("ai_required") and shot.get("ai_lut") not in (
            "warm", "greencut", "sun", "haze") and \
            "ai_lut" not in (
                shot.get(
                    "ai_presentation_dropped_incomplete")
                or []):
        raise RuntimeError(
            f"{shot.get('shot_id')}: ai_lutが無い/不正なため"
            "描画しません（演出判断はAI必須）")
    lut = _select_lut(shot, cfg) if shot.get("ai_lut") else None
    # fix129: GPU libplacebo LUT only when the measured bench
    # picked it; CPU lut3d remains the coexisting fallback.
    _lut_gpu = bool(lut) and not _force_cpu \
        and _gpu_state()["nvenc"] \
        and _lut_bench_choice()["lut"] == "gpu"
    _lut_seg_gpu = _lut_filter_segment(lut, True) if lut else None
    _lut_seg_cpu = _lut_filter_segment(lut, False) if lut else None
    if lut:
        filters.append(_lut_seg_gpu if _lut_gpu else _lut_seg_cpu)
    filters.append(f"fps={fps}")
    is_skill = bool(shot.get("skillshot"))
    source_kind = str(shot.get("source_kind") or "3d")
    # fix105: AI flash values were forced >=0.30 in validation and
    # reached 0.52 (white-out).  Execution cap 0.20.
    if cfg.get("ai_required"):
        _missing = [f for f in (
            "ai_flash_brightness", "ai_shake", "ai_saturation",
            "ai_contrast", "ai_bloom_opacity", "ai_punch",
            "ai_tier", "ai_transition",
            "ai_skillshot_emphasis", "ai_skillshot_timing",
            "ai_skillshot_color",
            "ai_transition_mask",
            "ai_transition_mask_seconds",
            "ai_transition_mask_strength",
            "ai_zoom_type", "ai_zoom_endpoint_timing",
            "ai_zoom_endpoint_offset_s", "ai_zoom_peak_pct",
            "ai_merihari_profile",
            "ai_merihari_hold_before_s",
            "ai_merihari_push_seconds",
            "ai_merihari_hold_after_s",
            "ai_merihari_pull_seconds",
            "ai_merihari_strength")
            if shot.get(f) is None]
        # fix233: warn-accepted incomplete mask/envelope
        # sets were dropped whole at apply (flagged).
        if shot.get("ai_transition_mask_dropped_incomplete"):
            _missing = [f for f in _missing
                        if not f.startswith(
                            "ai_transition_mask")]
        if shot.get("ai_merihari_dropped_incomplete"):
            _missing = [f for f in _missing
                        if not (f.startswith("ai_zoom_")
                                or f.startswith(
                                    "ai_merihari_"))]
        # fix235: warn-accepted presentation fields
        # dropped at apply (flagged) pass; unflagged
        # absence still stops named below.
        _dropped235 = shot.get(
            "ai_presentation_dropped_incomplete") or []
        if _dropped235:
            _missing = [f for f in _missing
                        if f not in _dropped235]
        if _missing:
            raise RuntimeError(
                f"{shot.get('shot_id')}: AIフィールド欠落 "
                f"{_missing} のため描画しません（演出判断はAI必須）")
    # Render flash safety cap is FLASH_RENDER_CAP (0.20;
    # the old fix118 comment said 0.10, code never matched).
    kfb = _clamp(
        shot.get("ai_flash_brightness"), 0.0,
        FLASH_RENDER_CAP,
        cfg.get("kill_flash_brightness", KILL_FLASH_DEFAULT))
    shake_scale = _clamp(shot.get("ai_shake"), 0.0,
                         SHAKE_CAP, 1.0)
    shake_amp = min(14.0, cfg.get("shake_amplitude", 10.0)
                    * shake_scale)
    shake_freq = _shake_freq_rad(cfg)
    if source_kind != "recording":
        # Only the replay/3D side is allowed to resize/zoom.  Recording
        # shots keep the original framing (normalised to the output canvas
        # by scale+pad only) as required by Aimin's multiangle rule.
        z_expr = _build_zoom_expr(shot, kill_rel, total_dur, fps, cfg)
        _be = shot.get("ai_beat_effect")
        if cfg.get("ai_required") and _be not in (
                "none", "camera_pulse", "effect_pulse", "both") \
                and "ai_beat_effect" not in (
                    shot.get(
                        "ai_presentation_dropped_incomplete")
                    or []):
            raise RuntimeError(
                f"{shot.get('shot_id')}: ai_beat_effectが無い/"
                "不正なため描画しません（演出判断はAI必須）")
        _bper = _safe_float(cfg.get("_beat_period"))
        _bphase = (_safe_float(shot.get("output_start"), 0.0)
                   - _safe_float(cfg.get("_beat_first"), 0.0))
        if _be in ("camera_pulse", "both") and _bper:
            # fix118: smooth raised-cosine pulse, cap halved
            z_expr = (f"({z_expr})+0.012*"
                      + _pulse_env_expr(
                          "in_time", -_bphase, _bper))
        if shake_amp > 0.5:
            env = f"exp(-pow((in_time-{kill_rel:.3f})/0.14,2))"
            shake_x = (
                f"{shake_amp:.2f}*{env}*"
                f"sin((in_time-{kill_rel:.3f})*{shake_freq:.1f}+0.8)")
            shake_y = (
                f"{shake_amp * 0.7:.2f}*{env}*"
                f"sin((in_time-{kill_rel:.3f})*"
                f"{shake_freq * 1.3:.1f}+0.3)")
        else:
            shake_x = "0"
            shake_y = "0"
        x_expr = f"iw/2-(iw/zoom/2)+({shake_x})"
        y_expr = f"ih/2-(ih/zoom/2)+({shake_y})"
        # fix111: 2x supersample zoompan; shake x2 in input px
        filters.append(_zoom_filter(
            z_expr, shake_x, shake_y, w, h, fps, cfg))
    else:
        # No zoompan / punch / shake: recording framing is untouched.
        shake_x = shake_y = "0"
    # fix111: kill effect is the AI's per-shot choice; only the
    # chosen effect fires (was flash+CA on every shot).
    # fix130: up to 2 mapped kill effects execute (was
    # first-wins); declared ai_kill_effect is the fallback.
    _effs = _effective_kill_effects(shot)
    _ke_names = [e for e, _s in _effs]
    _ke = _ke_names[0] if _ke_names else None
    _log_kill_effects_130(shot, _effs)
    if cfg.get("ai_required") and (
            (not _ke_names and "ai_kill_effect" not in (
                shot.get(
                    "ai_presentation_dropped_incomplete")
                or [])) or any(
                e not in _VALID_KILL_EFFECTS_130
                for e in _ke_names)):
        raise RuntimeError(
            f"{shot.get('shot_id')}: ai_kill_effectが無い/不正な"
            "ため描画しません（演出判断はAI必須）")
    _mb = shot.get("ai_motion_blur")
    if cfg.get("ai_required") and _mb not in (
            "none", "low", "medium", "strong") and \
            "ai_motion_blur" not in (
                shot.get(
                    "ai_presentation_dropped_incomplete")
                or []):
        raise RuntimeError(
            f"{shot.get('shot_id')}: ai_motion_blurが無い/不正な"
            "ため描画しません（演出判断はAI必須）")
    # fix130 safety clamps: blur layers max 2, bloom+glow+
    # aura opacity total max 0.18 (proportional).
    _blur_dropped = _blur_budget_dropped(
        shot, _effs,
        include_motion_blur=source_kind != "recording")
    _opacity_budget = _glow_opacity_budget(
        shot, kill_rel, cfg=cfg,
        bloom_default=(cfg.get("bloom_opacity", 0.26)
                       if "light_streak" in _ke_names
                       or (is_skill
                           and not cfg.get("ai_required"))
                       else 0.0))
    _mb_filter = _tmix_filter(_mb)
    if _mb_filter and source_kind != "recording" \
            and "motion_blur" not in _blur_dropped:
        filters.append(_mb_filter)
    # fix236: camera-jump transition window (blur/flash/
    # explicit whip only; default cut adds nothing),
    # regardless of whole-shot motion_blur choice.
    _jump_filter = _cam_jump_filter(shot)
    if _jump_filter and source_kind != "recording":
        filters.append(_jump_filter)
    bright_terms = []
    flash_width = 0.11 if is_skill else 0.09  # fix121 restored
    if not _ke_names or any(
            e in ("flash", "bloom_burst") for e in _ke_names):
        bright_terms.append(
            f"{kfb:.3f}*exp(-pow((t-{kill_rel:.3f})/"
            f"{flash_width:.2f},2))")
        # fix130 grouped shot: the same AI flash also fires
        # at the other emphasis kills in the one-cut shot.
        _gstart = _safe_float(shot.get("start"), 0.0)
        for _t in shot.get("group_emphasis_kill_times") or []:
            _rel = _safe_float(_t)
            if _rel is None:
                continue
            _rel -= _gstart
            if abs(_rel - kill_rel) < 0.05 or not (
                    0.0 <= _rel <= total_dur):
                continue
            bright_terms.append(
                f"{kfb:.3f}*exp(-pow((t-{_rel:.3f})/"
                f"{flash_width:.2f},2))")
    else:
        bright_terms.append("0")
    # fix110: no program-added anticipation/secondary flash;
    # the AI flash_brightness term above is the whole flash.
    bright_expr = "+".join(bright_terms)
    eq_parts = [f"brightness='{bright_expr}'"]
    # fix110: AI saturation/contrast on every shot, exactly as
    # chosen (safety clamp only, no program ramp/boost).
    _ss_pulse = _skillshot_pulse(shot, kill_rel, cfg=cfg)
    _ss_fx = _skillshot_fx(shot, kill_rel, cfg=cfg)
    _base_sat = _safe_float(cfg.get("ai_base_saturation"))
    if _base_sat is not None or _safe_float(
            shot.get("ai_saturation")) is not None:
        # fix215: base saturation fixed for all shots when
        # declared; per-shot value is legacy/climax only.
        _sat = _clamp(_base_sat if _base_sat is not None
                      else shot.get("ai_saturation"),
                      0.90, 1.25, 1.0)  # fix226 base fixed, no blowout
        _sat_expr = f"{_sat:.3f}"
        _be2 = shot.get("ai_beat_effect")
        _bper2 = _safe_float(cfg.get("_beat_period"))
        if _be2 in ("effect_pulse", "both") and _bper2:
            _bph2 = (_safe_float(shot.get("output_start"), 0.0)
                     - _safe_float(cfg.get("_beat_first"), 0.0))
            _sat_expr += (
                "+0.07*" + _pulse_env_expr(
                    "t", -_bph2, _bper2))
        if "monochrome_flash" in _ke_names:
            # fix119: >=100ms gaussian envelope (no on/off step)
            _sat_expr = (f"({_sat_expr})*(1-0.92*exp(-pow("
                         f"(t-{kill_rel:.3f})/0.11,2)))")
        if _ss_pulse and _ss_pulse[1] > 0:
            # fix114: AI skillshot emphasis as a smooth
            # saturation pulse at the AI-chosen moment.
            _sat_expr += (
                f"+{_ss_pulse[1]:.3f}*exp(-pow("
                f"(t-{_ss_pulse[0]:.3f})/0.24,2))")
        eq_parts.append(f"saturation='{_sat_expr}'")
    _base_con = _safe_float(cfg.get("ai_base_contrast"))
    if _base_con is not None or _safe_float(
            shot.get("ai_contrast")) is not None:
        eq_parts.append("contrast={:.3f}".format(_clamp(
            _base_con if _base_con is not None
            else shot.get("ai_contrast"), CONTRAST_RANGE[0],
            CONTRAST_RANGE[1], 1.0)))
    # fix156: skip a provably identity eq layer (flash 0,
    # saturation 1, contrast 1, no pulse terms).  Any real
    # AI value keeps the layer exactly as before.
    _eq_identity = (
        bright_expr in ("0", "0.000*exp(-pow((t-"
                        f"{kill_rel:.3f})/{flash_width:.2f},2))")
        and all(part in ("saturation='1.000'",
                         "contrast=1.000")
                for part in eq_parts[1:]))
    if not _eq_identity:
        filters.append(f"eq={':'.join(eq_parts)}:eval=frame")
    ca = int(_clamp(cfg["kill_ca_shift"], 0, 6,
                    DEFAULT_CONFIG["kill_ca_shift"]))
    if _ke_names and "ca_pulse" not in _ke_names:
        ca = 0
    elif "ca_pulse" in _ke_names and ca <= 0:
        # fix130: cfg kill_ca_shift is forced 0 (fix101), so
        # an AI-chosen ca_pulse never executed; execution
        # amplitude when the AI actually chose it
        ca = 6  # fix145 chromatic clamp <=6px
    if ca > 0:
        # Event CA only (never a constant CA layer outside the impact).
        # A short gate at the kill; no between() and no full-shot shift.
        ca_val = min(6, ca + (2 if is_skill else 0)
                     + (_ss_pulse[2] if _ss_pulse else 0))
        ca_width = 0.18 if is_skill else 0.12
        filters.append(
            f"rgbashift=rh={ca_val}:bh=-{ca_val}:"
            f"enable='lt(abs(t-{kill_rel:.3f}),{ca_width:.2f})'")
    # fix119 kill effects beyond the bright family; fix130
    # executes BOTH effective effects via the shared builder
    # (radial_blur is now a real ROI-protected radial graph,
    # light_streak its streak graph in this path too).
    filters.extend(_kill_effect_filters(
        _effs, shot, kill_rel, w, h, cfg=cfg,
        dropped=_blur_dropped,
        opacity_budget=_opacity_budget))
    # fix125: fx_/col_ techniques execute for every kill
    # effect (was nested under rotate_tilt, so e.g. col_*
    # silently did nothing on 13/14 effects).
    filters.extend(_technique_extra_filters(
        shot, kill_rel, cfg=cfg, w=w, h=h,
        dropped=_blur_dropped,
        opacity_budget=_opacity_budget))
    _wash = _skillshot_wash_filter(_ss_fx)
    if _wash:
        filters.append(_wash)
    # fix164: AI-judged effect-peak emphasis window (before
    # the cinema bars, which are redrawn last in the final
    # grade -- fix163).
    filters.extend(_effect_peak_filters(shot))
    if bar > 0.0:  # fix156: bar=0 drawbox pair is a no-op
        filters.append(
            f"drawbox=x=0:y=0:w=iw:h=ih*{bar}:"
            "color=black:t=fill")
        filters.append(
            f"drawbox=x=0:y=ih*{1 - bar}:w=iw:h=ih*{bar}:"
            "color=black:t=fill")
    if cfg.get("vignette"):
        filters.append(f"vignette={cfg['vignette']}")
    # Film grain and all kill/SKILLSHOT text are abolished.  ai_text is
    # ignored even if an old cache still contains it.
    # fix130: light_streak executes as its own streak graph
    # in _kill_effect_filters; per-shot bloom is separate.
    per_shot_bloom = bool(
        cfg.get("bloom_enabled", True)
        and "light_streak" not in _ke_names
        and ((_safe_float(shot.get("ai_bloom_opacity")) is not None
              and float(shot["ai_bloom_opacity"]) > 0)
             or (is_skill and not cfg.get("ai_required"))))
    if "color_invert" in _ke_names:
        # fix119: negate overlay with 120ms alpha fades
        # (>=100ms envelope; a hard negate step flickers).
        _pre = ",".join(filters)
        _st = max(0.0, kill_rel - 0.12)
        vf = (
            f"{_pre},format=gbrp,split[isrc][ibase];"
            "[isrc]negate,format=yuva420p,"
            f"fade=t=in:st={_st:.3f}:d=0.12:alpha=1,"
            f"fade=t=out:st={kill_rel + 0.02:.3f}:d=0.12:"
            "alpha=1[inv];"
            "[ibase][inv]overlay=format=auto,"
            "format=yuv420p")
    elif _ss_fx and cfg.get("bloom_enabled", True):
        # fix125 fx_skill_glow timed to the skill centre.
        # fix130: one graph carries glow+bloom, both scaled
        # by the 0.18 bloom+glow+aura budget (bloom already
        # spent by a light_streak graph is not spent twice).
        sigma = _clamp(cfg.get("bloom_sigma"), 0.0, 200.0, 18.0)
        _op = _opacity_budget["glow"] + (
            0.0 if "light_streak" in _ke_names
            else _opacity_budget["bloom"])
        pre = ",".join(filters)
        vf = f"{pre}," + _skillshot_glow_graph(
            _ss_fx, w, h, sigma, opacity=_op)
    elif per_shot_bloom:
        opacity = _opacity_budget["bloom"]
        sigma = _clamp(cfg.get("bloom_sigma"), 0.0, 200.0, 18.0)
        pre = ",".join(filters)
        vf = (
            f"{pre},format=gbrp,split[bsrc][bbase];"
            # fix113: bloom is low-frequency; blur at half res
            # (sigma halved) and upscale.  Same look, less CPU.
            f"[bsrc]scale=iw/2:ih/2,gblur=sigma={sigma / 2:.2f},"
            f"scale={w}:{h}:flags=bilinear[bblur];"
            f"[bbase][bblur]blend=all_mode=screen:"
            f"all_opacity={opacity:.3f},format=yuv420p")
    else:
        filters.append("format=yuv420p")
        vf = ",".join(filters)
    cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
           *(_vulkan_device_args() if _lut_gpu else []),
           *([] if _force_cpu else
             _hwaccel_args(cuda_output=_scale_gpu)),
           "-accurate_seek",
           "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}",
           "-i", str(source_video)]
    if has_audio:
        g_b = cfg["game_audio_buildup_vol"]
        g_k = cfg["game_audio_kill_vol"]
        g_n = cfg["game_audio_normal_vol"]
        g_base = g_b if pad_before <= 0 else g_n
        # ステレオ48kに統一 (モノラル素材+placeholder混在時の
        # concat 不一致防止)。freeze pad 分は音声も遅らせて
        # kill 位置とゲーム音を合わせる。
        _delay = (f"adelay={int(round(pad_before * 1000))}|"
                  f"{int(round(pad_before * 1000))},"
                  if pad_before > 0.1 else "")
        af = (
            "aresample=48000,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"{_delay}"
            f"volume='{g_base:.3f}+({g_k:.3f}-{g_base:.3f})*"
            f"exp(-pow((t-{kill_rel:.3f})/0.18,2))'"
            f":eval=frame,"
            f"atrim=0:{total_dur:.3f},"
            f"asetpts=PTS-STARTPTS,"
            f"aresample=48000")
        audio_args = ["-af", af, "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-f", "lavfi", "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000"]
        # anullsrc は無限長。-shortest だけだと音声エンコードが
        # 先行して数時間分生成され続けるため、明示的に -t で切る。
        # -map を書くと映像も明示しないと音声だけのファイルになる
        audio_args = ["-map", "0:v:0", "-map", "1:a:0",
                      "-c:a", "aac",
                      "-b:a", "192k",
                      "-t", f"{total_dur:.3f}"]
    # fix113: shot base is an intermediate (ramp/xfade/grade
    # re-encode after it); crf12/fast instead of final crf14/
    # medium.  Final grade keeps cfg crf/preset untouched.
    # fix115: filmed video can end before total_dur (sparse
    # capture); pad with cloned last frame and trim so the video
    # stream itself spans total_dur, matching the audio/declared
    # duration instead of silently shortening the shot.
    vf = (vf + f",tpad=stop_mode=clone:stop=-1,"
          f"trim=0:{total_dur:.3f},setpts=PTS-STARTPTS")
    # fix141 single-encode: speed ramp joins the shot graph
    # (base+ramp were 2 encodes/shot).  Guarded: caller
    # falls back to the two-step path on any failure, and
    # MONTAGE_SINGLE_ENCODE=0 disables.  xfade+grade was
    # already 1 encode (fix113) and BGM mix is -c:v copy,
    # so per-shot is the remaining double encode.
    _segs = []
    if ramp is not None and \
            os.environ.get("MONTAGE_SINGLE_ENCODE") != "0":
        _segs = _ramp_segments(ramp, total_dur, target_dur)
        if all(abs(sg["speed"] - 1.0) < 0.01 for sg in _segs):
            _segs = []
    if _segs:
        _n = len(_segs)
        _parts = [f"[0:v]{vf}[vbase141]",
                  "[vbase141]split=" + str(_n) + "".join(
                      f"[vb{i}]" for i in range(_n))]
        if has_audio:
            _parts.append(f"[0:a]{af}[abase141]")
            _parts.append(
                "[abase141]asplit=" + str(_n) + "".join(
                    f"[ab{i}]" for i in range(_n)))
            for i, seg in enumerate(_segs):
                _sp = max(0.05, seg["speed"])
                _interp = (
                    _minterp_filter(fps)
                    if _sp < 0.98 else "")
                _parts.append(
                    f"[vb{i}]trim=start={seg['start']:.3f}:"
                    f"end={seg['end']:.3f},"
                    f"setpts=(PTS-STARTPTS)/{_sp:.4f}"
                    f"{_interp}[v{i}]")
                _parts.append(
                    f"[ab{i}]atrim=start={seg['start']:.3f}:"
                    f"end={seg['end']:.3f},"
                    f"asetpts=PTS-STARTPTS,"
                    f"{_atempo_chain(_sp)}[a{i}]")
        else:
            for i, seg in enumerate(_segs):
                _sp = max(0.05, seg["speed"])
                _interp = (
                    _minterp_filter(fps)
                    if _sp < 0.98 else "")
                _parts.append(
                    f"[vb{i}]trim=start={seg['start']:.3f}:"
                    f"end={seg['end']:.3f},"
                    f"setpts=(PTS-STARTPTS)/{_sp:.4f}"
                    f"{_interp}[v{i}]")
        _pad141 = ""
        if target_dur and float(target_dur) > 0:
            _pad141 = (",tpad=stop_mode=clone:stop=-1,"
                       f"trim=0:{float(target_dur):.3f},"
                       "setpts=PTS-STARTPTS")
        _parts.append(
            "".join(f"[v{i}]" for i in range(_n))
            + f"concat=n={_n}:v=1:a=0,fps={fps},"
            f"format=yuv420p{_pad141}[vout]")
        if has_audio:
            _parts.append(
                "".join(f"[a{i}]" for i in range(_n))
                + f"concat=n={_n}:v=0:a=1[aout]")
        else:
            _parts.append(
                "[1:a]aresample=48000,"
                "aformat=sample_fmts=fltp:"
                "channel_layouts=stereo[aout]")
        _fc141 = ";".join(_parts)
        with _fc_args(_fc141) as _fca:
            _cmd141 = cmd + _fca + [
                "-map", "[vout]", "-map", "[aout]",
                "-c:a", "aac", "-b:a", "192k"]
            if not has_audio:
                _cmd141 += ["-t", f"{float(target_dur or total_dur):.3f}"]
            _cmd141 += _enc_args(cfg=cfg) + [str(out_path)]
            try:
                _run(_cmd141)
            except RuntimeError as exc:
                if not _lut_gpu:
                    raise
                if _is_access_violation(exc) and not _force_cpu:
                    # fix156: crash is not libplacebo-specific
                    # (montage_34 CPU-lut3d+NVENC crashed too);
                    # trip the breaker, worker goes CPU-safe.
                    _trip_gpu_shot_circuit(exc)
                    raise
                _safe_print(
                    f"  [GPU-LUT] libplacebo failed ({exc}); "
                    "CPU lut3d fallback")
                _degraded222(
                    "gpu_lut_cpu_fallback",
                    f"libplacebo failed, CPU lut3d: {exc}")
                _drop = set(_vulkan_device_args())
                _cmd141 = [c for c in _cmd141
                           if c not in _drop]
                _cmd141[_cmd141.index("-filter_complex") + 1] = \
                    _fc141.replace(_lut_seg_gpu, _lut_seg_cpu)
                _run(_cmd141)
        _safe_print("  [SINGLE-ENCODE] shot base+ramp "
                    "1 encode")
        return
    cmd += ["-vf", vf] + audio_args + _enc_args(cfg=cfg) + [
        str(out_path)]
    try:
        _run(cmd)
    except RuntimeError as exc:
        if not _lut_gpu:
            raise
        if _is_access_violation(exc) and not _force_cpu:
            _trip_gpu_shot_circuit(exc)
            raise
        # fix129: GPU LUT failure never fails the render;
        # retry the same shot on the CPU lut3d segment.
        _safe_print(f"  [GPU-LUT] libplacebo failed ({exc}); "
                    "CPU lut3d fallback")
        _degraded222(
            "gpu_lut_cpu_fallback",
            f"libplacebo failed, CPU lut3d: {exc}")
        _vf_cpu = vf.replace(_lut_seg_gpu, _lut_seg_cpu)
        _drop = set(_vulkan_device_args())
        cmd = [c for c in cmd if c not in _drop]
        cmd[cmd.index("-vf") + 1] = _vf_cpu
        _run(cmd)


def _ramp_segments(ramp, in_dur=0.0, target_dur=None):
    """fix141: shared ramp parsing for the single-encode
    shot path and the legacy two-step path (coexistence)."""
    raw_segs = ramp.get("segments") if isinstance(ramp, dict) \
        else None
    segs = []
    if isinstance(raw_segs, (list, tuple)):
        for seg in raw_segs:
            if not isinstance(seg, dict):
                continue
            start = min(86400.0,
                        max(0.0, _safe_float(seg.get("start"), 0.0)))
            end = _safe_float(seg.get("end"))
            if end is not None:
                end = min(end, start + 600.0)
            # fix105: execution cap on fast segments (AI chose up
            # to 1.30 = fast-forward feel, montage_7).
            speed = min(1.12, _clamp(seg.get("speed"), 0.05, 16.0, 1.0))
            if end is None or end - start < 0.01:
                continue
            segs.append({"start": start, "end": end,
                         "speed": speed})
    segs = segs[:64]
    if in_dur > 0:
        segs = [
            {"start": seg["start"],
             "end": min(seg["end"], in_dur + 0.05),
             "speed": seg["speed"]}
            for seg in segs if seg["start"] < in_dur]
        segs = [seg for seg in segs
                if seg["end"] - seg["start"] >= 0.01]
    target_dur = _safe_float(target_dur)
    if target_dur and target_dur > 0:
        total_out = sum(
            (s["end"] - s["start"]) / max(0.05, s["speed"])
            for s in segs)
        if total_out > 0 and abs(total_out - target_dur) > 0.01:
            # fix104: 尺合わせで全速度を大きく掛け直すと早送り/
            # スロー過剰になる。補正は±10%まで、残りは尺差を許容。
            factor = max(0.90, min(1.10, total_out / target_dur))
            segs = [
                {"start": s["start"], "end": s["end"],
                 "speed": round(
                     max(0.3, min(2.5, s["speed"] * factor)), 3)}
                for s in segs]
    return segs


def _ramp_filter_parts(segs, fps, has_audio, target_dur=None,
                       v_in="[0:v]", a_in="[0:a]"):
    parts = []
    for i, seg in enumerate(segs):
        speed = max(0.05, seg["speed"])
        # fix111: slow segments interpolate frames instead of
        # duplicating them (judder = perceived fps drop).
        # fix113: was speed<0.85; AI slow 0.85 cap meant
        # 0.85-0.98 segments duplicated frames (montage_11
        # duplicate ratio 4.7% vs montage_10 2.1%).
        _interp = (_minterp_filter(fps)
                   if speed < 0.98 else "")
        parts.append(
            f"{v_in}trim=start={seg['start']:.3f}:"
            f"end={seg['end']:.3f},"
            # STARTPTS を引かないと絶対PTSが残り、concat後の
            # fps フィルタが隙間を複製フレームで埋めて尺が膨らむ
            f"setpts=(PTS-STARTPTS)/{speed:.4f}{_interp}[v{i}]")
        if has_audio:
            atempo = _atempo_chain(speed)
            parts.append(
                f"{a_in}atrim=start={seg['start']:.3f}:"
                f"end={seg['end']:.3f},"
                f"asetpts=PTS-STARTPTS,{atempo}[a{i}]")
    v_in = "".join(f"[v{i}]" for i in range(len(segs)))
    _pad = ""
    if target_dur and target_dur > 0:
        # fix115: same duration-integrity pad as shot base.
        _pad = (f",tpad=stop_mode=clone:stop=-1,"
                f"trim=0:{target_dur:.3f},setpts=PTS-STARTPTS")
    parts.append(
        f"{v_in}concat=n={len(segs)}:v=1:a=0,"
        f"fps={fps},format=yuv420p{_pad}[vout]")
    if has_audio:
        a_in = "".join(f"[a{i}]" for i in range(len(segs)))
        parts.append(
            f"{a_in}concat=n={len(segs)}:v=0:a=1[aout]")
    return parts


def _apply_speed_ramp_per_segment(in_path, out_path, ramp, fps,
                                   has_audio, target_dur=None,
                                   cfg=None):
    fps = int(_clamp(fps, 1, 240, FPS))
    _in_info = _probe_video_info(in_path)
    _in_dur = _in_info["duration"] if _in_info else 0.0
    segs = _ramp_segments(ramp, _in_dur, target_dur)
    if not segs or all(abs(sg["speed"] - 1.0) < 0.01
                       for sg in segs):
        if _is_same_path(in_path, out_path):
            return
        try:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(in_path),
                  "-map", "0:v:0", "-map", "0:a?",
                  "-c", "copy", str(out_path)])
        except Exception as _exc:
            _except_log("speed_ramp_copy_fallback", _exc)
            shutil.copyfile(str(in_path), str(out_path))
        return
    parts = _ramp_filter_parts(segs, fps, has_audio, target_dur)
    fc = ";".join(parts)
    # 入力=出力の上書きで入力を壊さない
    dest, tmp_dest = out_path, None
    if _is_same_path(in_path, out_path):
        fd, tmp_dest = tempfile.mkstemp(
            prefix="montage-ramp-", suffix=".mp4",
            dir=str(Path(str(out_path)).parent))
        os.close(fd)
        dest = tmp_dest
    try:
        with _fc_args(fc) as fc_args:
            if has_audio:
                cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                       "-i", str(in_path), *fc_args,
                       "-map", "[vout]", "-map", "[aout]",
                       *_enc_args(cfg=cfg),
                       "-c:a", "aac", "-b:a", "192k",
                       str(dest)]
            else:
                cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                       "-i", str(in_path), *fc_args,
                       "-map", "[vout]",
                       *_enc_args(cfg=cfg), "-an",
                       str(dest)]
            _run(cmd)
        if tmp_dest:
            os.replace(tmp_dest, str(out_path))
    except Exception:
        if tmp_dest:
            try:
                os.unlink(tmp_dest)
            except OSError:
                pass
        raise


def _critic_grade_eq(delta):
    """fix199: per-shot critic contrast/saturation delta as
    an eq filter for the join stage (shot render reused)."""
    if not isinstance(delta, dict):
        return ""
    parts = []
    c = _safe_float(delta.get("contrast"))
    if c and abs(c - 1.0) > 0.005:
        parts.append(f"contrast={max(0.8, min(1.4, c)):.4f}")
    sat = _safe_float(delta.get("saturation"))
    if sat and abs(sat - 1.0) > 0.005:
        parts.append(
            f"saturation={max(0.7, min(1.6, sat)):.4f}")
    return ("eq=" + ":".join(parts) + ",") if parts else ""


# Single source: constants.py.  Xfade list is the director
# vocabulary minus "cut"; masks identical to director list.
_VALID_XFADE_TRANSITIONS = XFADE_TRANSITIONS
_VALID_TRANSITION_MASKS218 = VALID_TRANSITION_MASKS


def _transition_mask_filter(mask, seconds, strength,
                            dur, centre, fps, w, h):
    """fix218: AI-judged boundary mask effect filter for
    one clip edge (centre = 0 head / dur tail), masking
    the scene-transition stop feeling.  Returns "" for
    none/legacy rows; AI-required plans are gated
    upstream, so an absent mask there stops named
    instead of reaching here as a program default.
    Envelopes are >=50ms gaussian/smooth (no 1-frame
    step); blur/glitch/motion use timeline enable over
    the AI window."""
    sec = _safe_float(seconds)
    st = _safe_float(strength)
    if mask not in _VALID_TRANSITION_MASKS218 \
            or mask == "none" or sec is None \
            or st is None or sec < 0.05 or st < 0.05:
        return ""
    sec = min(sec, 0.60)
    st = min(st, 1.0)
    width = max(sec / 2.0, 0.025)
    gauss = (f"exp(-pow((t-{centre:.3f})"
             f"/{width:.3f},2))")
    enable = f"lt(abs(t-{centre:.3f}),{sec / 2:.3f})"
    if mask == "flash_mask":
        return (f"eq=brightness='{0.35 * st:.4f}*{gauss}'"
                ":eval=frame,")
    if mask == "dark_mask":
        return (f"eq=brightness='{-0.45 * st:.4f}*{gauss}'"
                ":eval=frame,")
    if mask == "blur_mask":
        return (f"gblur=sigma={2.0 + 10.0 * st:.2f}"
                f":enable='{enable}',")
    if mask == "motion_blur_mask":
        return f"tmix=frames=3:enable='{enable}',"
    if mask == "glitch_mask":
        shift = max(1, round(8 * st))
        return (f"rgbashift=rh={shift}:bh=-{shift}"
                f":enable='{enable}',"
                f"eq=saturation='1+{0.5 * st:.4f}*{gauss}'"
                ":eval=frame,")
    if mask == "zoom_mask":
        amp = 0.25 * st
        z = (f"(1+{amp:.4f}*exp(-pow(((n/{fps:.3f})"
             f"-{centre:.3f})/{width:.3f},2)))")
        return (f"crop=w='trunc(iw/{z}/2)*2'"
                f":h='trunc(ih/{z}/2)*2'"
                ":x='(iw-ow)/2':y='(ih-oh)/2',"
                f"scale={w}:{h}:flags=bicubic,")
    if mask == "whip_mask":
        amp = min(50.0, w * 0.03) * st
        return (f"crop=w='trunc(iw*0.92/2)*2':h=ih"
                f":x='(iw-ow)/2+{amp:.2f}"
                f"*exp(-abs((n/{fps:.3f})-{centre:.3f})"
                f"/{width:.3f})"
                f"*sin(((n/{fps:.3f})-{centre:.3f})*40)'"
                ":y=0,"
                f"scale={w}:{h}:flags=bicubic,")
    return ""


def _boundary_overlaps(transitions, count, fade=None):
    """fix216 single source of truth: boundary overlap list
    shared by video xfade and game-audio placement.
    All-cut (name cut OR duration<=0.01, unified) = concat,
    overlap 0.  Cut = 0.01 floor.  Valid AI transition =
    its seconds clamped to the 0.15 safety cap (existing
    execution cap, AI value itself unchanged in plan).
    Missing/invalid row = default fade (legacy rows only;
    AI direction validation names missing fields upstream).
    montage_53 12s double: audio/video overlap mismatch
    left 81ms of both beds audible after +18.84dB boost."""
    fade = XFADE_DURATION if fade is None else max(
        0.0, min(XFADE_DURATION, _safe_float(
            fade, XFADE_DURATION)))
    rows = transitions if isinstance(
        transitions, (list, tuple)) else []
    n = max(0, int(count or 0))
    if n and len(rows) >= n and all(
            isinstance(r, (list, tuple)) and len(r) >= 2
            and (r[0] == "cut"
                 or (_safe_float(r[1]) is not None
                     and _safe_float(r[1]) <= 0.01))
            for r in rows[:n]):
        return [0.0] * n
    out = []
    for i in range(n):
        row = rows[i] if i < len(rows) else None
        if isinstance(row, (list, tuple)) and row:
            if row[0] == "cut":
                out.append(0.01)
                continue
            sec = _safe_float(row[1]) if len(row) > 1 else None
            if row[0] in _VALID_XFADE_TRANSITIONS \
                    and sec is not None:
                out.append(max(0.01, min(fade, sec)))
                continue
        out.append(fade)
    return out


def _xfade_chain_impl(clips_and_durations, out_path,
                      fade_duration, transition="fade",
                      fade_in=0.5, fade_out=1.0,
                      has_audio=False, transitions=None,
                      grade=None, cpu_safe=False,
                      grade_deltas=None):
    # fix113: grade=(cfg, beat_times, fps) applies final
    # grading inside this encode (final crf/preset), removing
    # the separate grading pass.  None = intermediate crf12/fast.
    # fix101: transitions = AI-chosen [(type, seconds), ...] per
    # boundary (into shot 2..n); each clamped to <=0.15s.
    clips = []
    if isinstance(clips_and_durations, (list, tuple)):
        for item in clips_and_durations:
            try:
                path, dur = item
            except (TypeError, ValueError) as _exc:
                _except_log("xfade_clip_skipped", _exc)
                continue
            if path:
                clips.append(
                    (path, max(0.1, min(600.0,
                                        _safe_float(dur, 0.1)))))
    if not clips:
        raise ValueError("結合するクリップがありません")
    clips_and_durations = clips
    # Aimin rule: crossfades never exceed 0.15s (long fades read as a
    # slow dissolve, not a beat cut).  Anything larger is clamped.
    fade_duration = _clamp(
        fade_duration, 0.0, XFADE_DURATION, XFADE_DURATION)
    # fix183: montage_42 black segments were only the
    # head fade-in (0.117s) + tail fade-out (0.35s);
    # cap them shorter so no long pure-black head/tail.
    # fix210: head/tail fades prohibited (Aimin); parameters
    # kept for call-site compat but never executed.
    fade_in = 0.0
    fade_out = 0.0
    _grade_parts, _grade_label, _grade_cfg = [], "[vf]", None
    if grade is not None:
        _gcfg, _gbeats, _gfps = grade
        _grade_cfg = _sanitize_cfg(_gcfg)
        if cpu_safe:
            _grade_cfg = dict(_grade_cfg)
            _grade_cfg["_force_cpu_render"] = True
        _grade_parts, _grade_label, _gbp = _grade_filter_parts(
            _grade_cfg, _gbeats, _gfps, "[vf]")
        if not _grade_parts:
            _grade_label = "[vf]"
    if cpu_safe:
        # fix143: CPU-safe final encode (libx264, no NVENC).
        # Final keeps cfg crf/preset quality; intermediate
        # keeps the crf12/fast contract.
        if _grade_cfg is not None:
            _enc = ["-c:v", "libx264",
                    "-crf", str(_grade_cfg.get("crf", 14)),
                    "-preset",
                    str(_grade_cfg.get("preset", "medium"))]
        else:
            _enc = ["-c:v", "libx264", "-crf", "12",
                    "-preset", "fast"]
    else:
        _enc = _enc_args(final=_grade_cfg is not None,
                         cfg=_grade_cfg)
    if len(clips_and_durations) == 1:
        path, dur = clips_and_durations[0]
        vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        if _grade_parts:
            fc1 = ";".join([f"[0:v]{vf}[vf]"] + _grade_parts)
            with _fc_args(fc1) as fc_args:
                cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                       "-i", str(path), *fc_args,
                       "-map", _grade_label]
                if has_audio:
                    cmd += ["-map", "0:a?", "-c:a", "aac",
                            "-b:a", "192k"]
                else:
                    cmd += ["-an"]
                cmd += _enc + ["-pix_fmt", "yuv420p",
                               str(out_path)]
                _run(cmd)
            return
        if has_audio:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   "-i", str(path), "-vf", vf,
                   *_enc,
                   "-c:a", "aac", "-b:a", "192k",
                   "-pix_fmt", "yuv420p", str(out_path)]
        else:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   "-i", str(path), "-vf", vf,
                   *_enc, "-an",
                   "-pix_fmt", "yuv420p", str(out_path)]
        _run(cmd)
        return
    # xfade は解像度/fps/timebase/形式が全入力で一致しないと
    # 即エラーになるため、先頭クリップ基準に正規化する
    _first = _probe_video_info(clips_and_durations[0][0])
    _nw = _nh = _nfps = None
    if _first and _first.get("width") and _first.get("height"):
        _nw = max(16, int(_first["width"]) // 2 * 2)
        _nh = max(16, int(_first["height"]) // 2 * 2)
        _nfps = _clamp(_first.get("fps"), 1, 240, FPS)
    # fix122: when every clip already matches the target size,
    # scale/pad (and the hwdownload round-trip) are pure waste
    # -- skip them.  Otherwise the scale block follows the
    # measured CPU/GPU bench winner.
    _clip_infos = [_probe_video_info(_p)
                   for _p, _ in clips_and_durations]
    # fix209: SAR/probe pre-assert on actual intermediate files.
    # Inputs are normalized in-filter (setsar=1 at chain end), so
    # a raw SAR mismatch is logged with counts; a missing probe
    # (cannot normalize safely) aborts BEFORE concat/xfade runs.
    # fix210: raw inputs are normalized in-filter (scale/pad,
    # fps, format=yuv420p, settb=AVTB, setsar=1 at chain end),
    # so the assert is on the NORMALIZED spec every input
    # will carry into xfade/concat: mismatches must be 0.
    # Missing probe / unknown target cannot be normalized
    # safely and stops before concat/xfade.  Raw mismatches
    # are logged with counts (attempt6 visibility).
    from .stabilize209 import probe_mismatch_problems as _pmp209
    _raw_problems = _pmp209(_clip_infos)
    if not _nw or not _nh or not _nfps:
        raise ValueError(
            "concat/xfade pre-assert: normalization target "
            f"unknown nw={_nw} nh={_nh} fps={_nfps} "
            f"raw={_raw_problems} (fix210)")
    _normalized = [{
        "width": _nw, "height": _nh, "pix_fmt": "yuv420p",
        "fps": round(float(_nfps), 3), "time_base": "1/1000000",
        "sar": "1:1"} for _ in _clip_infos]
    _probe_problems209 = _pmp209(_normalized)
    # pix_fmt/time_base/sar are overwritten by normalization;
    # only unprobeable inputs or unknown geometry stop.
    _missing = [x for x in _raw_problems
                if "probe_missing" in x
                or ":width_missing" in x
                or ":height_missing" in x
                or ":fps_missing" in x]
    _safe_print(
        f"  [SAR-CHECK] inputs={len(_clip_infos)} "
        f"raw_mismatches={len(_raw_problems)} "
        f"mismatches={len(_probe_problems209)} "
        f"target={_nw}x{_nh}@{_nfps} {_raw_problems[:6]}")
    if _missing or _probe_problems209:
        raise ValueError(
            "concat/xfade pre-assert failed: "
            f"missing={_missing} "
            f"normalized={_probe_problems209} "
            "(fix210; concat/xfade not run)")
    _same_size = bool(_nw) and all(
        bool(_inf)
        and int(_inf.get("width") or 0) == _nw
        and int(_inf.get("height") or 0) == _nh
        for _inf in _clip_infos)
    # fix125: aspect already matching -> exact scale, no pad
    # pass after the hwdownload round trip.
    _aspect_match = bool(_nw) and all(
        bool(_inf) and _inf.get("width") and _inf.get("height")
        and abs(int(_inf["width"]) / int(_inf["height"])
                - _nw / _nh) < 0.01
        for _inf in _clip_infos)
    _scale_gpu = (not cpu_safe and _gpu_state()["nvenc"]
                  and not _same_size
                  and _bench_block_choice()["scale"] == "gpu")
    inputs = []
    for path, _ in clips_and_durations:
        # fix116 GPU: NVDEC decode keeping frames on GPU for
        # scale_cuda normalization below (only when scaling
        # on GPU; otherwise plain NVDEC with auto-download).
        if _scale_gpu:
            inputs += [*_hwaccel_args(),
                       "-hwaccel_output_format", "cuda"]
        elif not cpu_safe and _gpu_state()["nvenc"]:
            inputs += _hwaccel_args()
        inputs += ["-i", str(path)]
    shortest = min(d for _, d in clips_and_durations)
    fade = max(0.01, min(fade_duration, shortest * 0.4))
    # fix144: validate xfade inputs against ffprobe reality.
    # Declared durations can exceed the real video stream
    # (speed-ramp / sparse capture); offset+duration then
    # overshoots and ffmpeg dies at frame=0 (4294967274,
    # other-clip failure 2026-12-22, CPU retry also died
    # because the filter, not the encoder, was invalid).
    _xfade_bad = []
    for _i, ((_p, _d), _inf) in enumerate(
            zip(clips_and_durations, _clip_infos)):
        _real = _safe_float((_inf or {}).get("video_duration"),
                            0.0) or 0.0
        _safe_print(
            f"  [XFADE-CHECK] in{_i} declared={_d:.3f}s "
            f"real_video={_real:.3f}s "
            f"fps={(_inf or {}).get('fps')} "
            f"size={(_inf or {}).get('width')}x"
            f"{(_inf or {}).get('height')} "
            f"audio={bool((_inf or {}).get('audio'))}")
        if _real and _real < fade + 0.05:
            _xfade_bad.append(_i)
        elif _real and _d > _real + 0.25:
            # clamp declared to reality; tpad clone fills
            # only the small remainder
            clips_and_durations[_i] = (_p, _real)
    if has_audio and any(
            not (_inf or {}).get("audio")
            for _inf in _clip_infos):
        _safe_print(
            "  [XFADE_SKIP] has_audio=True but some input "
            "has no audio stream; video-only join")
        has_audio = False
    if _xfade_bad:
        _safe_print(
            f"  [XFADE_SKIP] inputs {_xfade_bad} shorter than "
            f"fade={fade:.3f}s; hard-cut concat fallback")
        transitions = [("cut", 0.0)] * (len(clips_and_durations) - 1)
    n = len(clips_and_durations)
    vparts = []
    if _nw:
        for i in range(n):
            _dur_i = clips_and_durations[i][1]
            if _same_size:
                _gpu_norm = ""
            elif _scale_gpu and _aspect_match:
                _gpu_norm = (
                    f"scale_cuda={_nw}:{_nh}:"
                    "interp_algo=lanczos:force_divisible_by=2,"
                    "hwdownload,format=nv12,")
            elif _scale_gpu:
                _gpu_norm = (
                    f"scale_cuda={_nw}:{_nh}:"
                    "force_original_aspect_ratio=decrease:"
                    "interp_algo=lanczos:force_divisible_by=2,"
                    # pad_cuda broken in BtbN 8.1 (measured
                    # hwdownload context error); CPU pad after
                    # download, scale stays GPU.
                    "hwdownload,format=nv12,"
                    f"pad={_nw}:{_nh}:(ow-iw)/2:(oh-ih)/2,")
            elif _aspect_match:
                _gpu_norm = (
                    f"scale={_nw}:{_nh}:flags=lanczos"
                    ":force_divisible_by=2,")
            else:
                _gpu_norm = (
                    f"scale={_nw}:{_nh}:"
                    "force_original_aspect_ratio=decrease:"
                    "flags=lanczos:force_divisible_by=2,"
                    f"pad={_nw}:{_nh}:(ow-iw)/2:(oh-ih)/2,")
            _delta_eq = _critic_grade_eq(
                grade_deltas[i]
                if isinstance(grade_deltas, (list, tuple))
                and i < len(grade_deltas) else None)
            # fix218: boundary masks (head = mask of the
            # boundary into this clip, tail = mask of the
            # boundary into the next), AI-judged per
            # boundary in transitions[i-1]/[i] rows
            # (type, seconds, mask, mask_s, mask_strength).
            _mask218 = ""
            _rows218 = transitions if isinstance(
                transitions, (list, tuple)) else []
            if i > 0 and i - 1 < len(_rows218) \
                    and isinstance(_rows218[i - 1],
                                   (list, tuple)) \
                    and len(_rows218[i - 1]) >= 5:
                _r218 = _rows218[i - 1]
                _mask218 += _transition_mask_filter(
                    _r218[2], _r218[3], _r218[4],
                    _dur_i, 0.0, _nfps, _nw, _nh)
            if i < len(_rows218) \
                    and isinstance(_rows218[i],
                                   (list, tuple)) \
                    and len(_rows218[i]) >= 5:
                _r218 = _rows218[i]
                _mask218 += _transition_mask_filter(
                    _r218[2], _r218[3], _r218[4],
                    _dur_i, _dur_i, _nfps, _nw, _nh)
            vparts.append(
                f"[{i}:v]" + _gpu_norm + _delta_eq +
                # fix95: webm-derived clips carry ms-timebase PTS;
                # settb alone does not rescale them, so xfade saw
                # ~0-length inputs and output collapsed to one shot
                # (real: 5x5.15s -> 4.9s).  Rebase PTS first.
                # fix115: also pad/trim to the declared duration;
                # a video stream shorter than declared (montage_12
                # sparse capture) made xfade offsets overshoot and
                # the join shrank 57.28s -> 47.98s.
                f"fps={_nfps:.3f},format=yuv420p,"
                + _mask218 +
                f"tpad=stop_mode=clone:stop=-1,"
                f"trim=0:{_dur_i:.3f},"
                # fix209: setsar=1 at END of chain (after
                # scale/pad/fps/tpad/trim), fix208 moved here.
                f"setpts=PTS-STARTPTS,settb=AVTB,setsar=1[vin{i}]")
        prev = "[vin0]"
    else:
        prev = "[0:v]"
    _overlaps = _boundary_overlaps(transitions, n - 1, fade)
    def _boundary(i):
        # fix216: duration from the shared overlap list so
        # picture and game audio shrink identically.
        row = None
        if isinstance(transitions, (list, tuple)) \
                and i - 1 < len(transitions):
            row = transitions[i - 1]
        t = row[0] if isinstance(row, (list, tuple)) and row \
            else None
        if t == "cut":
            return "fade", _overlaps[i - 1]
        if t in _VALID_XFADE_TRANSITIONS:
            return t, _overlaps[i - 1]
        is_last_pair = (i == n - 1)
        return ("fadeblack"
                if is_last_pair and transition == "dip_finale"
                else "fade"), _overlaps[i - 1]
    # fix139: every boundary a hard cut (neg_no_xfade)
    # -> concat instead of an xfade chain of 0.01s fades.
    # Same encode/grade/audio; xfade filter cost removed.
    _all_cut = bool(_nw) and n > 1 and all(
        o == 0.0 for o in _overlaps)
    if _all_cut:
        total_dur = sum(d for _, d in clips_and_durations)
        fo_st = max(fade_in, total_dur - fade_out)
        _vin = "".join(f"[vin{i}]" for i in range(n))
        vparts.append(f"{_vin}concat=n={n}:v=1:a=0[vx]")
        vparts.append("[vx]null[vf]")  # fix210 no fades
        aparts = []
        if has_audio:
            for i, (_, dur) in enumerate(clips_and_durations):
                aparts.append(
                    f"[{i}:a]aresample=48000,"
                    "aformat=sample_fmts=fltp:"
                    "channel_layouts=stereo,"
                    f"atrim=0:{dur:.3f},"
                    f"asetpts=PTS-STARTPTS[a{i}]")
            a_in = "".join(f"[a{i}]" for i in range(n))
            aparts.append(
                f"{a_in}concat=n={n}:v=0:a=1[aout]")
        fc = ";".join(vparts + _grade_parts + aparts)
        with _fc_args(fc) as fc_args:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args,
                   "-map", _grade_label]
            if has_audio:
                cmd += ["-map", "[aout]", "-c:a", "aac",
                        "-b:a", "192k"]
            else:
                cmd += ["-an"]
            cmd += _enc + ["-pix_fmt", "yuv420p",
                           str(out_path)]
            _run(cmd)
        return
    cumulative = clips_and_durations[0][1]
    for i in range(1, n):
        trans, fade_i = _boundary(i)
        offset = max(0.0, cumulative - fade_i)
        out_label = f"[vx{i}]" if i < n - 1 else "[vx]"
        _src = f"[vin{i}]" if _nw else f"[{i}:v]"
        vparts.append(
            f"{prev}{_src}xfade=transition={trans}:"
            f"duration={fade_i:.3f}:offset={offset:.3f}"
            f"{out_label}")
        prev = out_label
        cumulative = cumulative + clips_and_durations[i][1] - fade_i
    total_dur = cumulative
    fo_st = max(fade_in, total_dur - fade_out)
    vparts.append("[vx]null[vf]")  # fix210 no fades
    aparts = []
    if has_audio:
        for i, (_, dur) in enumerate(clips_and_durations):
            _anorm = ("aresample=48000,"
                      "aformat=sample_fmts=fltp:"
                      "channel_layouts=stereo,")
            if i < n - 1:
                # fix216: per-boundary overlap, not global
                # fade (140ms/boundary drift on cut rows).
                trim_dur = max(0.1, dur - _overlaps[i])
                aparts.append(
                    f"[{i}:a]{_anorm}atrim=0:{trim_dur:.3f},"
                    f"asetpts=PTS-STARTPTS[a{i}]")
            else:
                aparts.append(
                    f"[{i}:a]{_anorm}asetpts=PTS-STARTPTS[a{i}]")
        a_in = "".join(f"[a{i}]" for i in range(n))
        aparts.append(f"{a_in}concat=n={n}:v=0:a=1[aout]")
    fc = ";".join(vparts + _grade_parts + aparts)
    with _fc_args(fc) as fc_args:
        if has_audio:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args,
                   "-map", _grade_label, "-map", "[aout]",
                   *_enc,
                   "-c:a", "aac", "-b:a", "192k",
                   "-pix_fmt", "yuv420p", str(out_path)]
        else:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args,
                   "-map", _grade_label,
                   *_enc, "-an",
                   "-pix_fmt", "yuv420p", str(out_path)]
        _run(cmd)
    # fix95: FFmpeg 9.1 (PC PATH) xfade collapses the chain to about
    # one clip (real: 5x5.15s -> 4.9s, reproduced with mp4 inputs).
    # Verify the joined duration; if collapsed, redo as concat with
    # per-clip fades so every kill shot actually appears.
    _info = _probe_video_info(out_path)
    _got = _safe_float((_info or {}).get("duration"), 0.0) or 0.0
    if _got and _got < total_dur * 0.92:  # fix115 (was 0.8; montage_12 ratio 0.857 slipped through)
        cparts = []
        for i, (_, dur) in enumerate(clips_and_durations):
            fi = fade_in if i == 0 else fade
            fo = fade_out if i == n - 1 else fade
            norm = (f"scale={_nw}:{_nh}:"
                    "force_original_aspect_ratio=decrease:flags=lanczos"
                    ":force_divisible_by=2,"
                    f"pad={_nw}:{_nh}:(ow-iw)/2:(oh-ih)/2,"
                    f"fps={_nfps:.3f},format=yuv420p,"
                    f"trim=0:{dur:.3f},setpts=PTS-STARTPTS,setsar=1,"
                    if _nw else
                    f"trim=0:{dur:.3f},setpts=PTS-STARTPTS,")
            _fades = ""
            if fi > 0.001:
                _fades += f"fade=t=in:st=0:d={fi:.3f},"
            if fo > 0.001:
                _fades += (f"fade=t=out:"
                           f"st={max(0.0, dur - fo):.3f}:"
                           f"d={fo:.3f},")
            cparts.append(
                f"[{i}:v]{norm}{_fades}null[cv{i}]")
        v_in = "".join(f"[cv{i}]" for i in range(n))
        cparts.append(f"{v_in}concat=n={n}:v=1:a=0[vf]")
        caparts = []
        if has_audio:
            for i in range(n):
                caparts.append(
                    f"[{i}:a]aresample=48000,"
                    "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"asetpts=PTS-STARTPTS[ca{i}]")
            a_in = "".join(f"[ca{i}]" for i in range(n))
            caparts.append(f"{a_in}concat=n={n}:v=0:a=1[aout]")
        cfc = ";".join(cparts + _grade_parts + caparts)
        with _fc_args(cfc) as fc_args:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args, "-map", _grade_label]
            if has_audio:
                cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"]
            else:
                cmd += ["-an"]
            cmd += _enc + ["-pix_fmt", "yuv420p",
                           str(out_path)]
            _run(cmd)



def _xfade_chain(clips_and_durations, out_path, fade_duration,
                 transition="fade", fade_in=0.5, fade_out=1.0,
                 has_audio=False, transitions=None, grade=None,
                 grade_deltas=None):
    """fix143: final xfade/grade GPU crash (ffmpeg access
    violation 3221225477 in h264_nvenc, montage_30 retry)
    must not kill the whole generation.  Shot renders got a
    CPU-safe retry in fix138; the final chain had none.
    On any failure of the GPU chain, retry once fully
    CPU-safe (libx264, CPU scale/lut, no NVDEC/NVENC/
    scale_cuda) and log [FINAL-RENDER-RETRY]."""
    try:
        return _xfade_chain_impl(
            clips_and_durations, out_path, fade_duration,
            transition=transition, fade_in=fade_in,
            fade_out=fade_out, has_audio=has_audio,
            transitions=transitions, grade=grade,
            cpu_safe=False, grade_deltas=grade_deltas)
    except Exception as exc:
        _safe_print(
            "  [FINAL-RENDER-RETRY] final xfade/grade "
            f"failed ({str(exc)[:200]}); retrying CPU-safe "
            "(libx264, no NVDEC/NVENC)")
        try:
            Path(str(out_path)).unlink(missing_ok=True)
        except OSError:
            pass
        result = _xfade_chain_impl(
            clips_and_durations, out_path, fade_duration,
            transition=transition, fade_in=fade_in,
            fade_out=fade_out, has_audio=has_audio,
            transitions=transitions, grade=grade,
            cpu_safe=True, grade_deltas=grade_deltas)
        _safe_print(
            "  [FINAL-RENDER-RETRY] recovered on CPU-safe "
            "chain")
        _degraded222(
            "gpu_cpu_safe_fallback",
            "final xfade/grade rendered cpu-safe after "
            f"GPU chain failure: {str(exc)[:160]}")
        return result


def _classify_black_segments(segs, duration):
    """fix183: head/tail fade black vs middle defect black."""
    head, tail, middle = [], [], []
    for st, en in segs or []:
        if st <= 0.05:
            head.append((st, en))
        elif duration and en >= duration - 0.05:
            tail.append((st, en))
        else:
            middle.append((st, en))
    return {"head_fade": head, "tail_fade": tail,
            "middle": middle}


def _black_segments(path, min_dur=0.5):
    """fix138: ffmpeg blackdetect segments [(start,end)].
    The critic scored montage_27 black shots readability=5;
    black is detected programmatically before the critic."""
    _cached = None
    try:
        _st = Path(str(path)).stat()
        _cached = _SHARED_DECODE_CACHE.get(
            (str(Path(str(path)).resolve()), _st.st_size,
             _st.st_mtime_ns, 160, 90))
    except OSError:
        pass
    if _cached is not None:
        return list(_cached[1])
    try:
        _hw = (["-hwaccel", "cuda"]
               if _gpu_state().get("nvenc") else [])
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", *_hw, "-i",
             str(path), "-vf",
             f"scale=320:-2,blackdetect=d={min_dur}:pix_th=0.10",
             "-an", "-f", "null", "-"],
            capture_output=True, text=True, timeout=300)
    except Exception as _exc:
        _except_log("black_segments_detect", _exc,
                    once=True)
        return []
    if proc.returncode:
        _except_log(
            "black_segments_decode_rc",
            RuntimeError(f"ffmpeg rc={proc.returncode}"),
            once=True)
    segs = []
    for m in re.finditer(
            r"black_start:([0-9.]+) black_end:([0-9.]+)",
            proc.stderr or ""):
        segs.append((float(m.group(1)), float(m.group(2))))
    return segs


def _black_shot_ids(path, shots):
    """Shot ids whose output window is >50% black."""
    segs = _black_segments(path)
    bad = []
    for sh in shots or []:
        if not isinstance(sh, dict):
            continue
        a = _safe_float(sh.get("output_start"), 0.0)
        b = _safe_float(sh.get("output_end"), 0.0)
        if b - a < 0.5:
            continue
        black = sum(max(0.0, min(b, e) - max(a, st))
                    for st, e in segs)
        if black > 0.5 * (b - a):
            bad.append(sh.get("shot_id") or "?")
    return bad


def _generate_placeholder_shot(shot, cfg, out_path):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    dur = max(0.3, min(600.0,
              _safe_float(shot.get("output_end"), 0.0)
              - _safe_float(shot.get("output_start"), 0.0)))
    w, h = cfg["resolution"]
    fps = cfg["fps"]
    _run([
        FFMPEG, "-y", "-hide_banner", "-nostats",
        "-f", "lavfi",
        "-i", f"color=c=black:s={w}x{h}:d={dur:.3f}:r={fps}",
        "-f", "lavfi",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-t", f"{dur:.3f}",
        *_enc_args(),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest", str(out_path),
    ])


def _render_one_shot_worker(shot, idx, source_video, cfg,
                            tmp_dir, fps, source_duration,
                            has_audio):
    """fix138: a failed shot retries on a CPU-safe chain
    (no NVDEC/NVENC/Vulkan libplacebo -- the montage_27
    access-violation combo under parallel GPU workers).
    Black placeholder fill is abolished: the caller
    excludes a still-failing shot and recomposes."""
    if not isinstance(shot, dict):
        shot = {}
    tmp_dir = Path(tmp_dir)
    if shot.get("skip_render"):
        return (idx, None, 0.0, has_audio,
                f"skipped: {shot.get('skip_reason', 'unknown')}")
    last_err = None
    # fix156: breaker tripped -> CPU-safe directly (same
    # successful path as the old 5th attempt).
    _attempts = (True,) if _gpu_shot_circuit_tripped() \
        else (False, True)
    for attempt, cpu_safe in enumerate(_attempts):
        _t_attempt = time.monotonic()
        try:
            cfg_try = dict(cfg or {})
            if cpu_safe:
                cfg_try["_force_cpu_render"] = True
            base = tmp_dir / f"base-{idx:03d}.mp4"
            ramped = tmp_dir / f"shot-{idx:03d}.mp4"
            target_dur = (
                _safe_float(shot.get("output_end"), 0.0)
                - _safe_float(shot.get("output_start"), 0.0))
            try:
                _render_shot_base(
                    shot, source_video, cfg_try, ramped, fps,
                    source_duration, has_audio,
                    ramp=shot.get("speed_ramp") or {},
                    target_dur=target_dur)
            except Exception as _se_exc:
                if not cpu_safe and _is_access_violation(_se_exc):
                    # fix156: two-step GPU base crashed the
                    # same way in montage_34; skip it.
                    _trip_gpu_shot_circuit(_se_exc)
                    raise
                _safe_print(
                    f"  [SINGLE-ENCODE] shot {idx + 1} "
                    f"fallback two-step: "
                    f"{str(_se_exc)[:120]}")
                _render_shot_base(shot, source_video, cfg_try,
                                  base, fps, source_duration,
                                  has_audio)
                _apply_speed_ramp_per_segment(
                    base, ramped,
                    shot.get("speed_ramp") or {},
                    fps, has_audio, target_dur=target_dur,
                    cfg=cfg_try)
            info = _probe_video_info(ramped)
            dur_s = ((info.get("video_duration")
                      or info["duration"]) if info else 0.0)
            if cpu_safe and len(_attempts) > 1:
                _safe_print(
                    f"  [RENDER-RETRY] shot {idx + 1} "
                    "recovered on CPU-safe chain")
                _degraded222(
                    "gpu_cpu_safe_fallback",
                    f"shot {idx + 1} rendered cpu-safe "
                    "after GPU path failure")
            elif cpu_safe:
                _degraded222(
                    "gpu_cpu_safe_fallback",
                    f"shot {idx + 1} rendered cpu-safe "
                    "(gpu circuit tripped earlier)")
            _safe_print(
                f"  [RENDER-ATTEMPT] shot {idx + 1} "
                f"path={'cpu-safe' if cpu_safe else 'gpu'} "
                f"result=ok "
                f"elapsed_s={time.monotonic() - _t_attempt:.1f}")
            return idx, ramped, max(0.3, dur_s), has_audio, None
        except Exception as exc:
            last_err = exc
            _safe_print(
                f"  [RENDER-ATTEMPT] shot {idx + 1} "
                f"path={'cpu-safe' if cpu_safe else 'gpu'} "
                f"result=fail "
                f"elapsed_s={time.monotonic() - _t_attempt:.1f} "
                f"err={str(exc)[:100]}")
            if not cpu_safe and _is_access_violation(exc):
                _trip_gpu_shot_circuit(exc)
            _safe_print(
                f"  [RENDER-RETRY] shot {idx + 1} attempt "
                f"{attempt + 1} "
                f"({'cpu-safe' if cpu_safe else 'gpu'}) "
                f"failed: {str(exc)[:160]}")
    import traceback
    return (idx, None, 0.0, has_audio,
            f"{type(last_err).__name__}: {last_err}\n"
            f"{traceback.format_exc()[-400:]}")


def _audio_mean_db(path):
    """fix141: mean volume dB of first audio stream."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i",
             str(path), "-map", "0:a:0", "-af",
             "volumedetect", "-vn", "-f", "null", "-"],
            # fix159: ffmpeg stderr carries Japanese lyric
            # metadata; text=True alone decodes as cp932 on
            # this PC and the reader thread dies, returning
            # no stderr (montage_37 bgm_mean_db=None).
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        m = re.findall(r"mean_volume:\s*(-?[0-9.]+) dB",
                       proc.stderr or "")
        return float(m[-1]) if m else None
    except Exception as _exc:
        _except_log("audio_mean_db", _exc, once=True)
        return None

def _audio_mean_peak_db(path):
    """fix218: mean+peak from ONE volumedetect decode
    (was two full decodes of the same track)."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i",
             str(path), "-map", "0:a:0", "-af",
             "volumedetect", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=300)
        _err = proc.stderr or ""
        _m = re.findall(
            r"mean_volume:\s*(-?[0-9.]+) dB", _err)
        _p = re.findall(
            r"max_volume:\s*(-?[0-9.]+) dB", _err)
        return (float(_m[-1]) if _m else None,
                float(_p[-1]) if _p else None)
    except Exception as _exc:
        _except_log("audio_mean_peak_db", _exc, once=True)
        return None, None


def _sanitize_game_segment(seg, out_path, progress=print):
    """fix190: mute capture-garbage bursts in a game segment.

    montage_43 crackle (Aimin: audio "biribiri"): the
    shot-012 chunk0 process-loopback capture contains
    20ms+10ms+9ms of full-scale (+-1.0) random-noise
    bursts and exact-zero dropout runs, while its normal
    peak is 0.032 and the re-captured chunk1 of the same
    scene peaks at 0.032 with no bursts.  Nothing checked
    segment integrity: leveling used the burst-inflated
    mean (-33.0 vs robust -45.7dB), pre-gain added
    +23.5dB and game_volume x1.306, so bursts entered
    the mix at about +19.8dBFS; single-pass dynamic
    loudnorm then crushed them to the 0.841 limiter and
    ducked the whole mix (BGM included) by ~20dB for
    40-80ms after each burst (final: 45.502/45.596/
    48.636s, sample delta up to 1.36, no clipping).
    Repair at the source: a 10ms window whose peak is
    >8x (+18dB) the median window peak is capture
    garbage, not game audio (clean segments measured
    max/median = 2.7-3.9); mute it with +-10ms padding
    and 5ms fades.  BGM continues over the hole.
    Unreadable/non-s16 segments pass through unchanged
    (logged), never silently."""
    try:
        import array as _array
        import wave as _wave
        with _wave.open(str(seg), "rb") as wf:
            ch, sw, sr = (wf.getnchannels(),
                          wf.getsampwidth(),
                          wf.getframerate())
            frames = wf.readframes(wf.getnframes())
        if sw != 2 or ch < 1 or sr <= 0:
            progress(
                "  [GAME_AUDIO] sanitize skip "
                f"(sampwidth={sw} ch={ch}) seg={seg}")
            return str(seg), {"hot_windows": 0}
        samples = _array.array("h")
        samples.frombytes(frames[:len(frames) // 2 * 2])
        win = max(1, sr // 100)  # 10ms
        nwin = len(samples) // (win * ch)
        if nwin < 10:
            return str(seg), {"hot_windows": 0}
        peaks = []
        for w in range(nwin):
            base = w * win * ch
            peaks.append(max(
                abs(v) for v in
                samples[base:base + win * ch]))
        nonzero = sorted(v for v in peaks if v > 0)
        if not nonzero:
            return str(seg), {"hot_windows": 0}
        median_peak = nonzero[len(nonzero) // 2]
        ceiling = max(8 * median_peak, median_peak + 1)
        hot = [w for w, v in enumerate(peaks)
               if v > ceiling]
        diag = {"median_win_peak": median_peak,
                "ceiling": ceiling,
                "max_win_peak": max(peaks),
                "hot_windows": len(hot)}
        if not hot:
            return str(seg), diag
        mute = [False] * nwin
        for w in hot:
            for k in range(max(0, w - 1),
                           min(nwin, w + 2)):
                mute[k] = True
        fade = max(1, sr // 200)  # 5ms
        for w in range(nwin):
            if not mute[w]:
                continue
            for i in range(win):
                pos = w * win + i
                # fade only at mute-region edges
                edge = min(
                    i if not (w > 0 and mute[w - 1])
                    else fade,
                    (win - 1 - i)
                    if not (w + 1 < nwin and mute[w + 1])
                    else fade)
                gain = 0.0
                if edge < fade:
                    gain = 1.0 - (edge + 1) / (fade + 1)
                for c in range(ch):
                    j = pos * ch + c
                    samples[j] = int(samples[j] * gain)
        out = Path(str(out_path))
        with _wave.open(str(out), "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(samples.tobytes())
        spans = []
        for w in hot:
            if spans and w - spans[-1][1] <= 3:
                spans[-1][1] = w
            else:
                spans.append([w, w])
        diag["hot_spans_s"] = [
            [round(a / 100.0, 3), round((b + 1) / 100.0, 3)]
            for a, b in spans]
        progress(
            "  [GAME_AUDIO] sanitize muted capture "
            f"garbage seg={Path(str(seg)).name} "
            f"hot_windows={len(hot)}/{nwin} "
            f"median_win_peak={median_peak} "
            f"max_win_peak={max(peaks)} "
            f"spans_s={diag['hot_spans_s']}")
        return str(out), diag
    except Exception as exc:
        progress(
            "  [GAME_AUDIO] sanitize failed "
            f"({exc!r}) seg={seg} (using original)")
        return str(seg), {"hot_windows": 0, "error": str(exc)}


def _audio_peak_db(path):
    """fix190: volumedetect max_volume dB (peak)."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i",
             str(path), "-map", "0:a:0", "-af",
             "volumedetect", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        m = re.findall(r"max_volume:\s*(-?[0-9.]+) dB",
                       proc.stderr or "")
        return float(m[-1]) if m else None
    except Exception as _exc:
        _except_log("audio_peak_db", _exc, once=True)
        return None


def _game_segment_path(shot):
    """Per-shot LoL PID capture segment wav for fix146 track."""
    ga = shot.get("game_audio") if isinstance(shot, dict) \
        else None
    if not isinstance(ga, dict):
        return None
    if ga.get("mode") not in ("process_loopback", "dor_sync"):
        return None
    for key in ("segment_source", "source"):
        src = ga.get(key)
        if src and Path(str(src)).is_file():
            if key == "source":
                seg = Path(str(src)).with_name(
                    Path(str(src)).stem + "_seg.wav")
                if seg.is_file():
                    return str(seg)
            return str(src)
    return None


def _leveling_gain_db(mean_db, reference_db,
                      max_boost_db=0.0, max_cut_db=6.0):
    """fix156 per-shot leveling gain (pure).

    Bring a shot's measured mean level toward the reference
    (median of the run's shots), boost clamped at +3dB (fix205: montage_48 quiet shots
    lifted +5.48/+5.22dB made off-screen sounds prominent;
    fix191: do not boost
    game audio into its capture noise) so a
    near-silent segment is not amplified into noise, cut
    clamped at -6dB.  Unmeasurable -> 0.
    """
    mean_db = _safe_float(mean_db)
    reference_db = _safe_float(reference_db)
    if mean_db is None or reference_db is None:
        return 0.0
    # fix210: attenuation only -- quiet game audio is never
    # lifted (montage_48 off-screen sounds); max_boost is
    # clamped to <=0 whatever a caller passes.
    return max(-abs(max_cut_db),
               min(0.0, min(abs(max_boost_db),
                            reference_db - mean_db)))


# fix211: chunk-end drift cap.  montage_49 attempt8 measured
# chunk_edge_max_abs_ms=119.3 under the fix205 120ms cap and
# Aimin heard overall drift; 40ms is below the ~50ms level
# where a skill sound visibly leads/lags its picture, while
# 30ms would roughly double hard cuts again for little gain.
FIX211_CHUNK_EDGE_MAX_S = 0.040
# fix211: audibility floor for the assembled game track
# (active-window mean).  montage_49 was -40.4dB overall and
# game audio was inaudible; warn only -- never boost game
# audio, never stop (Aimin raises volume on his side).
FIX211_AUDIBILITY_FLOOR_DB = -38.0


def _game_mean_basis(placement_mode, active_mean_db):
    """fix211: which mean feeds the fixed BGM balance.

    bed_1x (the current main path) was missing from the
    active-window list, so a duty<1 bed fed the diluted
    whole-track mean and BGM was cut extra (whole mix
    quieter, achieved offset misreported)."""
    if placement_mode in ("anchored_1x", "mixed",
                          "passthrough_1x", "bed_1x") \
            and _safe_float(active_mean_db) is not None:
        return "active_windows"
    return "track"


def _audibility_warn(active_mean_db,
                     floor_db=FIX211_AUDIBILITY_FLOOR_DB):
    """fix211 pure: True when recorded game level is so low
    the finished mix will be inaudible at normal playback
    (warn/log only; no boost, no stop)."""
    v = _safe_float(active_mean_db)
    return v is not None and v < floor_db


def _missing_game_audio_reason(shot, seg):
    """fix211 pure: explicit reason a shot has no game
    audio in the assembled track (shot-001 montage_49 was
    silently 8/9).  None when the shot is usable."""
    ga = shot.get("game_audio") if isinstance(shot, dict) \
        else None
    if seg and isinstance(ga, dict) \
            and ga.get("anchor_missing"):
        return "anchor_missing"
    if seg:
        return None
    if not isinstance(ga, dict):
        return "no_game_audio_diag"
    if ga.get("missing_reason"):
        return str(ga["missing_reason"])
    if ga.get("anchor_missing"):
        return "anchor_missing"
    if ga.get("silent"):
        return "silent"
    if ga.get("capture_error"):
        return f"capture_failed:{ga['capture_error']}"
    if ga.get("mode") == "bgm_only":
        return "mode_bgm_only"
    return "segment_missing"


def _cache_hit_rate(reused, total):
    """fix213: cache hit-rate for stage logs (pure)."""
    total = int(total or 0)
    return round((int(reused or 0) / total), 3) if total else None


def _xfade_identity(rendered, transitions, grade_deltas, cfg):
    """fix213: identity of an xfade_grade execution.

    Same rendered files (path+size+mtime), transitions,
    grade deltas and grade-relevant cfg => identical output,
    so a critic round may reuse it instead of re-encoding.
    """
    import hashlib as _hl
    import json as _js
    parts = []
    for path, dur in rendered or []:
        try:
            st = Path(str(path)).stat()
            parts.append([str(path), st.st_size,
                          int(st.st_mtime_ns), round(float(dur), 3)])
        except Exception:
            parts.append([str(path), None, None, dur])
    cfg = cfg or {}
    payload = {"rendered": parts,
               "transitions": transitions,
               "grade_deltas": grade_deltas,
               "bloom": cfg.get("bloom_opacity"),
               "beat_pulse": cfg.get("ai_beat_pulse")}
    return _hl.sha256(_js.dumps(
        payload, sort_keys=True, default=str).encode()).hexdigest()


def _stage_timing_summary(timings):
    """fix213: one-line stage summary for logs (pure)."""
    keys = ("adapt", "music_analysis", "replay_parse",
            "ai_master", "segment_selection", "planning",
            "ai_director", "camera_solve", "source_assign",
            "render", "ai_critic", "total")
    return " ".join(
        f"{k}={timings.get(k)}" for k in keys
        if isinstance(timings, dict) and k in timings)


def _game_balance(game_mean_db, bgm_mean_db, game_vol,
                  bgm_vol, game_max_db=None):
    """fix191 fixed game/BGM balance (pure, no ducking).

    Aimin 2026-12-23: game audio sounds small because the
    BGM is big; balance by LOWERING the BGM toward the
    game level instead of boosting the game audio
    (boosting also raises capture noise/crackle), and no
    final master loudness adjustment at all -- he sets
    playback volume himself.  Fixed balance only: target
    game mean = BGM mean -2.0dB (fix195, Aimin 2026-12-23:
    BGM may be much smaller, only slightly louder than
    game audio; AI ratio capped +-0.5dB), achieved by
    bgm_cut 0..18dB; game_extra_gain is never positive
    (only a trim when the game is already too loud
    relative to the BGM).  No sidechain ducking.
    Unmeasurable levels -> small bgm_cut plus a
    conservative -2dB game trim, never a game boost.
    """
    game_vol = _clamp(game_vol, 0.01, 1.0, 0.9)  # fix210 unity cap
    bgm_vol = _clamp(bgm_vol, 0.01, 4.0, 0.55)
    ratio_db = 20.0 * math.log10(game_vol / bgm_vol)
    # fix210: BGM advantage strictly +1.5..+2.0dB.
    target_offset = -1.75 + max(-0.25, min(0.25,
                                           0.15 * ratio_db))
    out = {"ratio_db": round(ratio_db, 2),
           "bgm_cut_db": 1.0,
           "target_offset_db": round(target_offset, 2),
           "game_extra_gain_db": -2.0,
           "achieved_offset_db": None}
    gm = _safe_float(game_mean_db)
    bm = _safe_float(bgm_mean_db)
    if gm is None or bm is None:
        # fix210: unmeasured levels cannot guarantee the
        # +1.5..+2.0dB BGM advantage; stop named instead of
        # guessing a cut/trim.
        raise ValueError(
            "game_audio_balance_unmeasured: "
            f"game_mean_db={game_mean_db!r} "
            f"bgm_mean_db={bgm_mean_db!r} (fix210)")
    bgm_base = bm + 20.0 * math.log10(bgm_vol)
    game_after = gm + 20.0 * math.log10(game_vol)
    # fix216 (Aimin 2026-12-25): recorded game audio may
    # be boosted after capture (sub approach, +20dB
    # class).  Filming/session volume is never raised,
    # so ear volume while filming is unchanged.  Boost
    # toward active mean -20dB, cap +24dB, and never
    # push measured peak above -3dB (limiter -1.5dBTP
    # remains ceiling only).  BGM is then lowered to
    # game+1.5..2.0dB; no ducking.
    boost = max(0.0, min(24.0, -20.0 - game_after))
    peak = _safe_float(game_max_db)
    if peak is not None:
        boost = max(0.0, min(boost,
                             -3.0 - (peak + 20.0 *
                                     math.log10(game_vol))))
    game_after += boost
    bgm_needed = game_after - target_offset
    if bgm_base >= bgm_needed:
        bgm_cut = max(0.0, min(40.0, bgm_base - bgm_needed))
        extra = boost
    else:
        bgm_cut = 0.0
        extra = boost + max(-24.0, min(0.0,
                    (bgm_base + target_offset) - game_after))
    achieved = (gm + 20.0 * math.log10(game_vol) + extra) - (bgm_base - bgm_cut)
    out["game_boost_db"] = round(boost, 2)
    out["game_peak_db"] = peak
    out["bgm_cut_cap_db"] = 40.0
    out["bgm_cut_cap_hit"] = bool(
        bgm_base >= bgm_needed
        and (bgm_base - bgm_needed) > 40.0)
    out["bgm_cut_db"] = round(bgm_cut, 2)
    out["game_extra_gain_db"] = round(extra, 2)
    out["achieved_offset_db"] = round(achieved, 2)
    return out

def _leading_silence_s(path, max_s=1.5, window_s=0.05):
    """fix156: leading near-silence of a PCM16 WAV segment.

    montage_34 shot-009: anchor missing -> trim from capture
    start, segment began with 0.8s of digital silence and
    the game audio ran ~0.8s late.  Returns seconds of
    leading windows whose RMS is far below the segment's
    own RMS (adaptive, capped).  Non-WAV/unreadable -> 0.
    """
    try:
        import struct as _struct
        import wave as _wave
        with _wave.open(str(path), "rb") as wf:
            if wf.getsampwidth() != 2:
                return 0.0
            rate = wf.getframerate()
            chans = max(1, wf.getnchannels())
            n = wf.getnframes()
            raw = wf.readframes(n)
    except Exception:
        return 0.0
    if not rate or len(raw) < 4:
        return 0.0
    total = len(raw) // 2
    vals = _struct.unpack("<%dh" % total, raw[:total * 2])
    if not vals:
        return 0.0
    overall = (sum(v * v for v in vals) / len(vals)) ** 0.5
    if overall <= 0:
        return 0.0
    # silence = RMS at least 25dB under the segment RMS,
    # and under an absolute -70dBFS ceiling either way.
    thresh = min(overall * 10 ** (-25.0 / 20.0),
                 32768.0 * 10 ** (-70.0 / 20.0) * 4)
    win = max(1, int(rate * chans * window_s))
    lead = 0
    while lead * win < len(vals):
        chunk = vals[lead * win:(lead + 1) * win]
        if not chunk:
            break
        rms = (sum(v * v for v in chunk) / len(chunk)) ** 0.5
        if rms > thresh:
            break
        lead += 1
        if lead * window_s >= max_s:
            break
    return round(min(max_s, lead * window_s), 3)


def _effective_transition_overlap(transitions, i):
    """fix216: delegate to _boundary_overlaps (single
    calculation shared with video).  Count unknown here,
    so pass i+1 boundaries; all-cut needs the full list,
    which callers with the shot count should prefer via
    _boundary_overlaps directly."""
    rows = transitions if isinstance(
        transitions, (list, tuple)) else []
    if i >= len(rows):
        return 0.0
    return _boundary_overlaps(rows, len(rows))[i]


def _audio_segment_mean_db(path, start_s, duration_s):
    """fix156: volumedetect mean dB of one music segment.

    fix159: decode ffmpeg stderr as utf-8/replace; the
    cp932 default killed the reader thread on Japanese
    lyric metadata and bgm_mean_db came back None on
    montage_37, disabling the measured balance."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats",
             "-ss", f"{max(0.0, _safe_float(start_s, 0.0)):.3f}",
             "-t", f"{max(0.1, _safe_float(duration_s, 0.1)):.3f}",
             "-i", str(path), "-map", "0:a:0", "-af",
             "volumedetect", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        m = re.findall(r"mean_volume:\s*(-?[0-9.]+) dB",
                       proc.stderr or "")
        return float(m[-1]) if m else None
    except Exception as _exc:
        _except_log("audio_segment_mean_db", _exc,
                    once=True)
        return None


# fix189: anchored 1x game-audio placement (Aimin
# 2026-12-23: slow AND fast segments alike -- capture game
# audio separately at 1x and fit it onto the scene it
# belongs to, so skill/kill/voice sounds are never slowed
# or sped up).  The fix177 1x capture already exists; the
# old track build then atempo-warped it by the video speed
# ramp, undoing that.  Anchored placement instead puts a
# short 1x event window on each measured anchor (kill,
# group kills, measured skill cast) with the anchor sample
# exactly on the output kill frame; everything outside the
# windows is silence in the game track (BGM only there).
# No onset/energy detection: the capture is the full LoL
# mix (minions, other lanes, ambience), so energy peaks
# are not the scene's events, while anchor times are known
# exactly from replay events.  Fixed windows are
# deterministic and their only sync error is the bounded
# drift away from the anchor inside a non-1x segment
# (window edges), never at the anchor itself.
_ANCHORED_KILL_PRE_S = 0.25
_ANCHORED_KILL_POST_S = 1.40
_ANCHORED_SKILL_PRE_S = 0.08
_ANCHORED_SKILL_POST_S = 0.85
_ANCHORED_FADE_S = 0.0  # fix210: no fades (hard cut)


def _game_audio_anchored_enabled():
    """fix189 switch: MONTAGE_GAME_AUDIO_ANCHORED=0 keeps
    the old atempo-warped track build (coexistence)."""
    return os.environ.get(
        "MONTAGE_GAME_AUDIO_ANCHORED", "1") != "0"


def _ramp_map_source_to_output(segs, t):
    """Output time of source time t under scaled ramp segs.

    segs are _ramp_segments output (source coords, speed
    already scaled +-10% to the slot exactly as the video
    path scales it), so map(kill_src) is the output kill
    frame the anchored window must land on.  t outside the
    declared segments extrapolates with the nearest
    segment speed (anchors should not live there; the
    planner rejects a primary kill far outside the slot).
    """
    t = _safe_float(t, 0.0)
    rows = [sg for sg in (segs or [])
            if isinstance(sg, dict)
            and _safe_float(sg.get("end")) is not None]
    if not rows:
        return t
    first = rows[0]
    if t <= first["start"]:
        return (t - first["start"]) / max(
            0.05, _safe_float(first.get("speed"), 1.0))
    out = 0.0
    prev = None
    for sg in rows:
        start = _safe_float(sg.get("start"), 0.0)
        end = _safe_float(sg.get("end"), start)
        speed = max(0.05, _safe_float(sg.get("speed"), 1.0))
        if prev is not None and t < start:
            # gap between declared segments (video concat
            # shows neither side); extrapolate at prev speed
            return out + (t - prev[1]) / prev[2]
        if t <= end:
            return out + (t - start) / speed
        out += (end - start) / speed
        prev = (start, end, speed)
    return out + (t - prev[1]) / prev[2]


def _anchored_game_windows(shot, src_dur, slot_dur, segs):
    """fix189 pure planner: 1x event windows for one shot.

    Coordinates: the 1x segment wav starts at shot start
    (fix177 capture trims start..end), so anchor_src =
    anchor_time - start; group_kill_times and a measured
    skill_cast_time (shot or its kill event, fix125 fields)
    convert the same way.  No measured cast -> no skill
    window (the 1.5s guess used for visual glow must not
    place a sound).  Returns (windows, info); windows is
    [] with info["fallback"] set when anchoring is not
    trustworthy for this shot (caller then uses the old
    warped build for that shot only, logged -- never a
    silently misplaced window).  Each window:
    {kind, anchor_src, anchor_out, src_start, src_end,
     out_start, out_end, fade_in, fade_out} with
    out_end-out_start == src_end-src_start (1x, no tempo
    change) and anchor_out == map(anchor_src).
    Overflow: windows clamp to the slot [0, slot_dur]
    (never leak into the next shot, fix156 invariant),
    trimming source so the anchor stays put.  Overlap
    between windows of one shot (skill->kill, group kills
    in a slow segment) is partitioned at a cut between
    the anchors: 1x audio cannot hit two anchors and stay
    continuous when video speed != 1, so anchors win and
    the join is a short fade, not double-played overlap.
    """
    info = {"fallback": None, "dropped": []}
    shot = shot if isinstance(shot, dict) else {}
    src_dur = _safe_float(src_dur, 0.0) or 0.0
    slot_dur = max(0.1, _safe_float(slot_dur, 0.1))
    if src_dur <= 0.05:
        info["fallback"] = "src_dur_unknown"
        return [], info
    speeds = [abs(_safe_float(sg.get("speed"), 1.0) - 1.0)
              for sg in (segs or []) if isinstance(sg, dict)]
    if speeds and max(speeds) <= 0.02 \
            and abs(src_dur - slot_dur) <= 0.05:
        # whole shot already 1x: pass through as before
        _end = min(src_dur, slot_dur)
        return ([{"kind": "passthrough_1x",
                  "anchor_src": None, "anchor_out": None,
                  "src_start": 0.0, "src_end": _end,
                  "out_start": 0.0, "out_end": _end,
                  "fade_in": 0.0, "fade_out": 0.0}],
                info)
    start = _safe_float(shot.get("start"))

    def _to_src(match_t):
        t = _safe_float(match_t)
        if t is None:
            return None
        return t - start if start is not None else t

    kills = []
    for _t in (shot.get("anchor_time"),
               shot.get("kill_time")):
        _src = _to_src(_t)
        if _src is not None:
            kills.append(_src)
            break
    if not kills:
        _pre = _safe_float(shot.get("pre_kill_seconds"))
        if _pre is not None:
            kills.append(_pre)
    for _t in shot.get("group_kill_times") or []:
        _src = _to_src(_t)
        if _src is not None and all(
                abs(_src - k) > 0.05 for k in kills):
            kills.append(_src)
    kills = sorted(k for k in kills
                   if -0.05 <= k <= src_dur + 0.05)
    if not kills:
        info["fallback"] = "kill_anchor_missing"
        return [], info
    primary_out = _ramp_map_source_to_output(segs, kills[0])
    if primary_out < -0.25 or primary_out > slot_dur + 0.25:
        info["fallback"] = "kill_anchor_outside_slot"
        return [], info
    anchors = [("kill", k, _ANCHORED_KILL_PRE_S,
                _ANCHORED_KILL_POST_S) for k in kills]
    cast = None
    for _k in ("ai_skill_cast_time", "skill_cast_time"):
        cast = _to_src(shot.get(_k))
        if cast is not None:
            break
    if cast is None:
        for _ev in shot.get("events") or []:
            if isinstance(_ev, dict):
                cast = _to_src(_ev.get("skill_cast_time"))
                if cast is not None:
                    break
    if cast is not None and 0.0 <= cast <= src_dur \
            and cast <= kills[0] + 0.05 and all(
                abs(cast - k) > 0.30 for k in kills):
        anchors.append(("skill", cast,
                        _ANCHORED_SKILL_PRE_S,
                        _ANCHORED_SKILL_POST_S))
    windows = []
    for kind, anchor, pre, post in anchors:
        anchor = max(0.0, min(src_dur, anchor))
        src_start = max(0.0, anchor - pre)
        src_end = min(src_dur, anchor + post)
        anchor_out = _ramp_map_source_to_output(segs, anchor)
        out_start = anchor_out - (anchor - src_start)
        out_end = out_start + (src_end - src_start)
        if out_start < 0.0:
            src_start += -out_start
            out_start = 0.0
        if out_end > slot_dur:
            src_end -= out_end - slot_dur
            out_end = slot_dur
        if src_end - src_start < 0.05 \
                or not (0.0 <= anchor_out <= slot_dur):
            info["dropped"].append(kind)
            continue
        windows.append({
            "kind": kind,
            "anchor_src": round(anchor, 3),
            "anchor_out": round(anchor_out, 3),
            "src_start": src_start, "src_end": src_end,
            "out_start": out_start, "out_end": out_end,
            "fade_in": _ANCHORED_FADE_S,
            "fade_out": _ANCHORED_FADE_S})
    if not any(w["kind"] == "kill" for w in windows):
        info["fallback"] = "kill_window_clamped_away"
        return [], info
    windows.sort(key=lambda w: w["out_start"])
    for prev, nxt in zip(windows, windows[1:]):
        if nxt["out_start"] >= prev["out_end"] - 1e-9:
            continue
        lo = prev["anchor_out"] + 0.10
        hi = nxt["anchor_out"] - 0.03
        split = (prev["anchor_out"]
                 + nxt["anchor_out"]) / 2.0
        if lo <= hi:
            split = max(lo, min(hi, split))
        split = max(prev["out_start"] + 0.05,
                    min(nxt["out_end"] - 0.05, split))
        prev["src_end"] -= prev["out_end"] - split
        prev["out_end"] = split
        prev["fade_out"] = min(prev["fade_out"], 0.04)
        nxt["src_start"] += split - nxt["out_start"]
        nxt["out_start"] = split
        nxt["fade_in"] = min(nxt["fade_in"], 0.04)
    windows = [w for w in windows
               if w["src_end"] - w["src_start"] >= 0.04]
    for w in windows:
        for _k in ("src_start", "src_end",
                   "out_start", "out_end"):
            w[_k] = round(w[_k], 3)
    return windows, info


def _detect_audio_onsets(path, min_spacing_s=0.25,
                         max_onsets=32):
    """fix196: measured skill/voice onsets in a 1x segment.

    Aimin 2026-12-23: skillshot sounds and voice lines drift
    in the single-anchor bed (montage_45 bed edges -55 to
    -185ms: every non-kill event plays early).  Detect
    energy onsets in the captured segment wav (10ms RMS
    windows, jump vs the preceding 150ms median) and return
    [{t, boundary, kind}] where boundary is the quietest
    point 40-300ms before the onset (chunk cut point, so
    no fade is needed).  Measurement only; placement is
    _game_audio_bed_window.  Non-PCM16/unreadable -> [].
    """
    try:
        import struct as _struct
        import wave as _wave
        with _wave.open(str(path), "rb") as wf:
            if wf.getsampwidth() != 2:
                return []
            rate = wf.getframerate()
            chans = max(1, wf.getnchannels())
            raw = wf.readframes(wf.getnframes())
    except Exception:
        return []
    if not rate or len(raw) < 4:
        return []
    total = len(raw) // 2
    vals = _struct.unpack("<%dh" % total, raw[:total * 2])
    win = max(1, int(rate * chans * 0.01))
    rms = []
    for i in range(0, len(vals) - win + 1, win):
        chunk = vals[i:i + win]
        rms.append((sum(v * v for v in chunk)
                    / len(chunk)) ** 0.5)
    if len(rms) < 30:
        return []
    overall = sorted(rms)[len(rms) // 2]
    # fix211: relative floor -- quiet captures (rms
    # 80-400, montage_49) had skill onsets under the
    # old absolute 60.0 floor and chunks stayed long.
    # Jump ratio + spacing + max count still bound
    # false splits.
    floor = max(12.0, overall * 0.5)
    onsets = []
    last_t = -min_spacing_s
    for i in range(15, len(rms) - 3):
        t = i * 0.01
        if t - last_t < min_spacing_s:
            continue
        prev = sorted(rms[i - 15:i])[7]
        cur = max(rms[i:i + 3])
        if cur < floor or cur < prev * 1.55:
            continue
        if rms[i] < cur * 0.7:
            continue
        lo = max(0, i - 30)
        hi = max(lo + 1, i - 4)
        b = min(range(lo, hi), key=lambda k: rms[k])
        onsets.append({"t": round(t, 3),
                       "boundary": round(b * 0.01, 3),
                       "kind": "onset",
                       "rms": round(cur, 1)})
        last_t = t
        if len(onsets) >= max_onsets:
            break
    return onsets


def _game_audio_bed_enabled():
    """fix193 switch: MONTAGE_GAME_AUDIO_BED=0 keeps the
    fix189 event-window placement (coexistence)."""
    return os.environ.get("MONTAGE_GAME_AUDIO_BED", "1") != "0"


def _fix205_mapping_enabled():
    """fix205 switch: MONTAGE_GAME_AUDIO_MAPPING=0 restores
    the fix196 chunk re-anchor behaviour exactly
    (coexistence; both paths stay working)."""
    return os.environ.get(
        "MONTAGE_GAME_AUDIO_MAPPING", "1") != "0"


def _dedup_audio_windows(windows, shot_start, used,
                         capture_origin=None):
    """fix205 pure: mute source-time ranges already heard
    in an earlier shot (montage_48 shot-005/007 overlapped
    3.21s and shot-010/012 3.38s of match time, so the
    same kill/announcer/skill sounds played twice).
    windows are bed windows in capture-source seconds;
    shot_start is the shot's match-time start, so a
    window covers match [shot_start+src_start,
    shot_start+src_end].  Portions intersecting `used`
    (list of match-time [lo,hi]) are cut out, splitting
    windows as needed; output placement of the surviving
    parts is unchanged (1x).  Returns (windows,
    dedup_seconds, used) with used extended by the
    surviving ranges.  Camera/presentation untouched."""
    used = [list(u) for u in (used or [])]
    out, dedup = [], 0.0
    # fix216: capture src 0 is match capture_origin
    # (shot.start + record offset, anchor-trimmed), not
    # shot.start.  Normalising here stops same-source
    # ranges hiding from dedup by the origin shift.
    start = _safe_float(capture_origin)
    if start is None:
        start = _safe_float(shot_start)
    for w in windows or []:
        if start is None:
            out.append(w)
            continue
        lo = start + w["src_start"]
        hi = start + w["src_end"]
        pieces = [(lo, hi)]
        for ulo, uhi in used:
            nxt = []
            for plo, phi in pieces:
                if uhi <= plo or ulo >= phi:
                    nxt.append((plo, phi))
                    continue
                dedup += min(phi, uhi) - max(plo, ulo)
                if ulo > plo:
                    nxt.append((plo, ulo))
                if uhi < phi:
                    nxt.append((uhi, phi))
            pieces = nxt
        for plo, phi in pieces:
            if phi - plo < 0.04:
                continue
            nw = dict(w)
            nw["src_start"] = round(plo - start, 3)
            nw["src_end"] = round(phi - start, 3)
            nw["out_start"] = round(
                w["out_start"] + (plo - lo), 3)
            nw["out_end"] = round(
                nw["out_start"] + (phi - plo), 3)
            out.append(nw)
            used.append([plo, phi])
    return out, round(dedup, 3), used


def _true_peak_dbtp(path):
    """fix205: decoded true peak (dBTP) via ffmpeg
    ebur128 peak=true; None when unmeasurable.  Logged
    pre/post AAC so crackle reports have numbers
    (montage_48 preview peak was only -15.5dBFS, so mix
    clipping was not the cause; this keeps it provable)."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i",
             str(path), "-map", "0:a:0", "-af",
             "ebur128=peak=true", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        m = re.findall(
            r"True peak:\s*(?:Peak:\s*)?(-?[0-9.]+) dBFS",
            proc.stderr or "")
        return float(m[-1]) if m else None
    except Exception as _exc:
        _except_log("true_peak_dbtp", _exc, once=True)
        return None



def _loudness_measure(path):
    """fix230: (integrated LUFS, true peak dBTP), one
    ebur128 pass.  The lufs_target diag field was
    record-only (never set, never used); post-mix
    measurement now drives the remix loop."""
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i",
             str(path), "-map", "0:a:0", "-af",
             "ebur128=peak=true", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        err = proc.stderr or ""
        m = re.findall(r"I:\s*(-?[0-9.]+) LUFS", err)
        tp = re.findall(
            r"True peak:\s*(?:Peak:\s*)?(-?[0-9.]+) dBFS",
            err)
        return (float(m[-1]) if m else None,
                float(tp[-1]) if tp else None)
    except Exception as _exc:
        _except_log("loudness_measure", _exc, once=True)
        return None, None


def _integrated_lufs(path):
    return _loudness_measure(path)[0]


# fix236 LUFS raise caps (production caller passes these;
# the pure defaults below keep the fix230 contract for
# existing callers/tests).  Basis in numbers: the game
# track peak is capped at -3dBFS at build and again in
# balance, so the old +6dB/remix x2 remixes could push
# game peaks to +9dBFS pre-limiter -- >=10.5dB of gain
# reduction against the 0.841 (-1.5dB) ceiling, i.e. the
# limiter, not the mix, sets the game sound (crackle /
# squash, Aimin verdict).  +2dB/remix and +3dB total keep
# game peaks <=0dBFS pre-limiter (<=1.5dB GR from game
# alone).  Extra limiter: old 2dB lowered the ceiling to
# -3.5dBTP, adding GR to every peak above -3.5dB; 1dB
# (-2.5dBTP floor) keeps the AAC overshoot margin
# without turning the ceiling into a squash control.
# Shortfall that caps cannot reach stays short and is
# reported lufs_target_unreached -- never forced.
FIX236_LUFS_MAX_GAME_GAIN_DB_PER_REMIX = 2.0
FIX236_LUFS_MAX_GAME_GAIN_DB_TOTAL = 3.0
FIX236_LUFS_MAX_LIMITER_EXTRA_DB = 1.0


def _lufs_remix_adjust(measured_lufs, target_lufs,
                       true_peak_dbtp=None,
                       bgm_cut_available_db=None,
                       max_game_gain_db=6.0,
                       max_limiter_extra_db=2.0,
                       crackle_detected=False):
    """fix230 pure: one remix step toward target LUFS.

    Shortfall is split: game gain up + BGM cut down (BGM
    back up toward its uncut level), never a uniform
    master raise and never ducking.  Too loud reverses.
    Each side moves at most 3dB per remix (max 2 remixes
    in the caller).  Peak ceiling: when true peak is
    already above -1.5dBTP and we would raise level, add
    up to 2dB extra limiter instead of clipping.
    fix236: production caps (see constants above) bound
    game gain / extra limiter, and crackle_detected
    blocks any raise outright (safe side: a crackling
    mix is never made louder to chase LUFS)."""
    measured = _safe_float(measured_lufs)
    target = _safe_float(target_lufs)
    if measured is None or target is None:
        return None
    delta = target - measured
    if abs(delta) <= 0.5:
        return {"delta_db": round(delta, 2),
                "game_gain_db": 0.0, "bgm_cut_delta_db": 0.0,
                "limiter_extra_db": 0.0, "done": True,
                "blocked_crackle": False}
    if delta > 0 and crackle_detected:
        return {"delta_db": round(delta, 2),
                "game_gain_db": 0.0, "bgm_cut_delta_db": 0.0,
                "limiter_extra_db": 0.0, "done": False,
                "blocked_crackle": True}
    half = max(-3.0, min(3.0, delta / 2.0))
    # BGM side can only move while a cut remains to give
    # back (raising) -- if none, game side takes the rest
    # (still capped 6dB per remix), and vice versa.
    bgm_move = half
    avail = _safe_float(bgm_cut_available_db)
    if delta > 0 and avail is not None:
        bgm_move = max(0.0, min(half, avail))
    _game_cap = max(0.0, _safe_float(max_game_gain_db, 6.0)
                    or 0.0)
    game_move = max(-6.0, min(_game_cap,
                              delta - bgm_move)) \
        if delta > 0 else half
    if delta < 0:
        bgm_move = half
    limiter_extra = 0.0
    tp = _safe_float(true_peak_dbtp)
    if delta > 0 and tp is not None and tp > -1.5:
        _lim_cap = max(0.0, _safe_float(
            max_limiter_extra_db, 2.0) or 0.0)
        limiter_extra = round(min(_lim_cap, tp + 1.5), 2)
    return {"delta_db": round(delta, 2),
            "game_gain_db": round(game_move, 2),
            "bgm_cut_delta_db": round(-bgm_move, 2),
            "limiter_extra_db": limiter_extra,
            "done": False, "blocked_crackle": False}


def _chunk_gap_metrics(windows, slot_dur):
    """fix217 pure: chunk gap/duty/shortest for ANY window
    placement (chunked bed already logged drift metrics;
    single bed / anchored / dedup-split pieces did not, so
    montage_54 ~10s crawling could not be checked per
    shot).  Gaps are silent intervals between consecutive
    pieces (>5ms); duty is union coverage of the slot."""
    slot = max(0.0, _safe_float(slot_dur, 0.0) or 0.0)
    rows = []
    for w in windows or []:
        if not isinstance(w, dict):
            continue
        a = _safe_float(w.get("out_start"))
        b = _safe_float(w.get("out_end"))
        if a is None or b is None or b <= a:
            continue
        rows.append((max(0.0, a),
                     min(slot, b) if slot > 0 else b))
    rows = [(a, b) for a, b in rows if b > a]
    rows.sort()
    if not rows:
        return {"chunk_count": 0, "gaps_n": 0,
                "gap_total_ms": round(slot * 1000.0, 1),
                "gap_max_ms": round(slot * 1000.0, 1),
                "gaps_per_s": 0.0, "duty": 0.0,
                "shortest_piece_ms": 0.0,
                "leading_gap_ms": round(slot * 1000.0, 1),
                "trailing_gap_ms": 0.0}
    union, cur_a, cur_b = 0.0, rows[0][0], rows[0][1]
    for a, b in rows[1:]:
        if a <= cur_b:
            cur_b = max(cur_b, b)
        else:
            union += cur_b - cur_a
            cur_a, cur_b = a, b
    union += cur_b - cur_a
    gaps = [rows[i + 1][0] - rows[i][1]
            for i in range(len(rows) - 1)]
    gaps = [g for g in gaps if g > 0.005]
    pieces = [b - a for a, b in rows]
    return {
        "chunk_count": len(rows),
        "gaps_n": len(gaps),
        "gap_total_ms": round(sum(gaps) * 1000.0, 1),
        "gap_max_ms": round(max(gaps, default=0.0)
                            * 1000.0, 1),
        "gaps_per_s": round(len(gaps) / slot, 3)
        if slot > 0 else 0.0,
        "duty": round(union / slot, 3) if slot > 0 else 0.0,
        "shortest_piece_ms": round(min(pieces) * 1000.0, 1),
        "leading_gap_ms": round(rows[0][0] * 1000.0, 1),
        "trailing_gap_ms": round(
            max(0.0, slot - rows[-1][1]) * 1000.0, 1),
    }


def _zero_cross_shift(samples, rate, t_s,
                      max_shift_s=0.005):
    """fix217 pure: nearest zero crossing to t_s within
    +-max_shift_s in a mono sample sequence.  Returns the
    shift in seconds (0.0 when t already crosses / no
    crossing in range).  No fade is involved: the cut
    point itself moves to where the waveform is ~0, so
    the hard join step shrinks instead of being ramped."""
    rate = int(rate or 0)
    if rate <= 0 or samples is None:
        return 0.0
    n = len(samples)
    if n < 2:
        return 0.0
    centre = int(round(max(0.0, _safe_float(t_s, 0.0)
                           or 0.0) * rate))
    span = max(1, int(round(max_shift_s * rate)))
    best = None
    for i in range(max(1, centre - span),
                   min(n, centre + span + 1)):
        a, b = samples[i - 1], samples[i]
        if a == 0 or b == 0 or (a < 0) != (b < 0):
            # minimise the hard-join step on BOTH sides
            # (prev last sample -> silence -> next first
            # sample), tie-break nearest to the planned cut
            cand = (max(abs(a), abs(b)),
                    abs(i - centre), i)
            if best is None or cand < best:
                best = cand
    if best is None:
        return 0.0
    return round((best[2] - centre) / rate, 6)


def _load_s16_wav(path):
    """(rate, channels, array('h')) or None.  Game segment
    wavs are PCM16 (onset/sanitize paths assume the same)."""
    try:
        import array as _array
        import wave as _wave
        with _wave.open(str(path), "rb") as wf:
            ch, sw, rate = (wf.getnchannels(),
                            wf.getsampwidth(),
                            wf.getframerate())
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or ch < 1 or rate <= 0:
            return None
        samples = _array.array("h")
        samples.frombytes(raw[:len(raw) // 2 * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        return rate, ch, samples
    except Exception:
        return None


def _apply_zero_cross_chunk_joins(windows, seg_path,
                                  slot_dur,
                                  max_shift_s=0.005):
    """fix217: move shared chunk-join cut points to the
    nearest zero crossing within +-5ms, WITHOUT any fade
    (click-guard fade is NOT authorised).  Only joins
    where prev.src_end == next.src_start (the bed chunk
    partition) move, and both sides move by the same
    shift, so: anchors stay exact, the output gap is
    unchanged, no source range is doubled or dropped,
    and dedup results are preserved.  Returns
    (windows, diag); unreadable segment -> unchanged."""
    diag = {"joins_n": 0, "adjusted_n": 0,
            "max_abs_shift_ms": 0.0, "shifts_ms": []}
    rows = [dict(w) for w in (windows or [])
            if isinstance(w, dict)]
    if len(rows) < 2:
        return rows, diag
    loaded = _load_s16_wav(seg_path)
    if loaded is None:
        diag["unreadable"] = True
        return rows, diag
    rate, ch, samples = loaded
    frames = len(samples) // ch

    def _mono(i):
        base = i * ch
        return sum(samples[base:base + ch]) / ch

    slot = _safe_float(slot_dur, 0.0) or 0.0
    for prev, nxt in zip(rows, rows[1:]):
        pe = _safe_float(prev.get("src_end"))
        ns = _safe_float(nxt.get("src_start"))
        if pe is None or ns is None or abs(pe - ns) > 0.001:
            continue
        diag["joins_n"] += 1
        # mono view around the join only (+-10ms margin)
        centre = int(round(pe * rate))
        lo = max(0, centre - int(rate * 0.01) - 2)
        hi = min(frames, centre + int(rate * 0.01) + 2)
        if hi - lo < 2:
            continue
        mono = [_mono(i) for i in range(lo, hi)]
        shift = _zero_cross_shift(
            mono, rate, (centre - lo) / rate, max_shift_s)
        if not shift:
            continue
        new_bound = pe + shift
        # safety: pieces stay >=15ms, anchors stay inside
        # their piece, output stays inside the slot.
        if new_bound - prev["src_start"] < 0.015:
            continue
        if nxt["src_end"] - new_bound < 0.015:
            continue
        pa = _safe_float(prev.get("anchor_src"))
        if pa is not None and pa > new_bound:
            continue
        na = _safe_float(nxt.get("anchor_src"))
        if na is not None and na < new_bound:
            continue
        if prev["out_end"] + shift < 0.0:
            continue
        if slot > 0 and nxt["out_start"] + shift > slot:
            continue
        prev["src_end"] = round(new_bound, 6)
        prev["out_end"] = round(prev["out_end"] + shift, 6)
        nxt["src_start"] = round(new_bound, 6)
        nxt["out_start"] = round(
            nxt["out_start"] + shift, 6)
        diag["adjusted_n"] += 1
        diag["shifts_ms"].append(round(shift * 1000.0, 2))
        diag["max_abs_shift_ms"] = max(
            diag["max_abs_shift_ms"],
            round(abs(shift) * 1000.0, 2))
    return rows, diag


def _limiter_proxy_stats(bgm_samples, game_samples,
                         ceilings=(0.891, 0.841)):
    """fix217 pure: pre-limiter mix statistics (proxy for
    limiter action; alimiter exposes no gain-reduction
    meter).  Inputs are the gained BGM/game sample
    sequences exactly as amix would sum them
    (normalize=0).  ceiling_hit_pct = % of samples whose
    |sum| exceeds each ceiling; gain-reduction proxy =
    overshoot above the final 0.841 ceiling, max and
    mean over hit samples.  Measurement only; levels and
    the limiter chain are unchanged."""
    bgm = bgm_samples or []
    game = game_samples or []
    n = max(len(bgm), len(game))
    if n == 0:
        return None
    ceilings = tuple(ceilings)
    hits = [0] * len(ceilings)
    peak = 0.0
    sumsq = 0.0
    final_ceiling = ceilings[-1]
    gr_sum_db = 0.0
    gr_hits = 0
    for i in range(n):
        x = (bgm[i] if i < len(bgm) else 0.0) \
            + (game[i] if i < len(game) else 0.0)
        ax = abs(x)
        if ax > peak:
            peak = ax
        sumsq += x * x
        for j, c in enumerate(ceilings):
            if ax > c:
                hits[j] += 1
        if ax > final_ceiling:
            gr_hits += 1
            gr_sum_db += 20.0 * math.log10(
                ax / final_ceiling)
    rms = math.sqrt(sumsq / n)
    return {
        "samples_n": n,
        "pre_peak_linear": round(peak, 4),
        "pre_peak_dbfs": round(
            20.0 * math.log10(peak), 2) if peak > 0
        else None,
        "pre_rms_dbfs": round(
            20.0 * math.log10(rms), 2) if rms > 0 else None,
        "crest_db": round(
            20.0 * math.log10(peak / rms), 2)
        if peak > 0 and rms > 0 else None,
        "ceiling_hit_pct": {
            str(c): round(100.0 * hits[j] / n, 4)
            for j, c in enumerate(ceilings)},
        "gain_reduction_proxy_max_db": round(
            20.0 * math.log10(peak / final_ceiling), 2)
        if peak > final_ceiling else 0.0,
        "gain_reduction_proxy_mean_hit_db": round(
            gr_sum_db / gr_hits, 3) if gr_hits else 0.0,
    }


def _decode_audio_f32(path, start_s, duration_s, gain):
    """Decode gained stereo f32 samples for the limiter
    proxy; None on any failure (log-only measurement,
    never blocks the mix)."""
    try:
        import array as _array
        dur = max(0.1, min(3600.0,
                           _safe_float(duration_s, 0.1)
                           or 0.1))
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats",
             "-ss", f"{max(0.0, _safe_float(start_s, 0.0) or 0.0):.3f}",
             "-t", f"{dur:.3f}", "-i", str(path),
             "-map", "0:a:0", "-af",
             "aresample=48000,"
             f"volume={_safe_float(gain, 1.0) or 0.0:.6f}",
             "-ac", "2", "-f", "f32le", "-"],
            capture_output=True, timeout=300)
        if proc.returncode != 0 or not proc.stdout:
            return None
        samples = _array.array("f")
        samples.frombytes(
            proc.stdout[:len(proc.stdout) // 4 * 4])
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    except Exception:
        return None


def _game_audio_bed_window(shot, src_dur, slot_dur, segs,
                           anchors=None):
    """fix193 pure planner: full-shot 1x game-audio bed.

    Aimin 2026-12-23: event windows entered like a humming
    swell (duty 0.27, ambient floor appearing for 1.65s);
    no fades on game audio.  Instead the whole shot's 1x
    capture plays continuously, anchored so the kill sound
    lands exactly on the output kill frame (capture sync
    offset already trimmed by fix177 anchor alignment).
    Slow segment: bed starts later / ends earlier than the
    stretched video, BGM fills the rest.  Fast: bed is
    trimmed at the slot edges.  No fades, no atempo, bed
    only (it already contains the kill sound; a separate
    kill track would double it).  Non-kill drift is
    unavoidable at 1x and is reported in ms at the bed
    edges and group-kill anchors.
    Returns (windows, info) in the fix189 window shape.
    """
    info = {"fallback": None, "dropped": []}
    shot = shot if isinstance(shot, dict) else {}
    src_dur = _safe_float(src_dur, 0.0) or 0.0
    slot_dur = max(0.1, _safe_float(slot_dur, 0.1))
    if src_dur <= 0.05:
        info["fallback"] = "src_dur_unknown"
        return [], info
    start = _safe_float(shot.get("start"))

    def _to_src(match_t):
        t = _safe_float(match_t)
        return t - start if (t is not None
                             and start is not None) else t

    kill_src = None
    for _t in (shot.get("anchor_time"), shot.get("kill_time")):
        kill_src = _to_src(_t)
        if kill_src is not None:
            break
    if kill_src is None:
        kill_src = _safe_float(shot.get("pre_kill_seconds"))
    if kill_src is None or not (-0.05 <= kill_src
                                <= src_dur + 0.05):
        info["fallback"] = "kill_anchor_missing"
        return [], info
    kill_src = max(0.0, min(src_dur, kill_src))
    # fix205 window clamp: bed audio may only come from
    # the visible source interval [start, end]; capture
    # tails beyond the picture never enter the mix.
    _vis_end = _safe_float(shot.get("end"))
    src_limit = src_dur
    if start is not None and _vis_end is not None \
            and _vis_end > start:
        src_limit = min(src_dur, _vis_end - start)
    info["visible_src_s"] = round(src_limit, 3)
    info["outside_window_events"] = 0
    kill_out = _ramp_map_source_to_output(segs, kill_src)
    if kill_out < -0.25 or kill_out > slot_dur + 0.25:
        info["fallback"] = "kill_anchor_outside_slot"
        return [], info
    # fix196: chunked multi-anchor bed.  Aimin 2026-12-23
    # heard skillshot/voice drift in montage_45: with one
    # kill anchor every other event plays early by the
    # speed-ramp integral (bed edges -55..-185ms).  Split
    # the 1x bed at quiet points before measured onsets
    # (skill/voice) plus the kill, and re-anchor each
    # chunk so its onset lands on the visual mapping.
    # Chunks stay 1x (no pitch/tempo change), cuts sit at
    # low-energy points so no fade is needed, overlaps in
    # fast segments trim at the next chunk, gaps in slow
    # segments are BGM-only.  MONTAGE_GAME_AUDIO_CHUNKED=0
    # restores the single bed below (coexistence).
    if anchors and os.environ.get(
            "MONTAGE_GAME_AUDIO_CHUNKED", "1") != "0":
        rows = []
        for a in anchors:
            if isinstance(a, dict):
                _t = _safe_float(a.get("t"))
                _b = _safe_float(a.get("boundary"))
                _k = a.get("kind") or "onset"
            else:
                _t, _b, _k = _safe_float(a), None, "onset"
            if _t is not None and 0.0 <= _t <= src_limit:
                rows.append({"t": _t, "boundary": _b,
                             "kind": _k})
            elif _t is not None:
                info["outside_window_events"] += 1
        rows.append({"t": kill_src, "boundary": None,
                     "kind": "kill"})
        for _t in shot.get("group_kill_times") or []:
            _g = _to_src(_t)
            if _g is not None and 0.0 <= _g <= src_limit:
                rows.append({"t": _g, "boundary": None,
                             "kind": "kill"})
        rows.sort(key=lambda r: r["t"])
        kept = []
        for r in rows:
            if kept and r["t"] - kept[-1]["t"] < 0.30:
                if r["kind"] == "kill" and \
                        kept[-1]["kind"] != "kill":
                    if kept[-1].get("boundary") is not None:
                        r["boundary"] = kept[-1]["boundary"]
                    kept[-1] = r
                continue
            kept.append(r)
        if len(kept) >= 2:
            bounds = []
            for idx, r in enumerate(kept):
                if idx == 0:
                    bounds.append(0.0)
                    continue
                b = r.get("boundary")
                if b is None:
                    b = r["t"] - 0.15
                b = max(kept[idx - 1]["t"] + 0.04,
                        min(r["t"] - 0.02, b))
                bounds.append(round(b, 3))
            bounds.append(round(src_limit, 3))
            chunks = []
            edge_drifts = []
            for idx, r in enumerate(kept):
                cs, ce = bounds[idx], bounds[idx + 1]
                if ce - cs < 0.04:
                    continue
                a_out = _ramp_map_source_to_output(
                    segs, r["t"])
                o_start = a_out - (r["t"] - cs)
                o_end = o_start + (ce - cs)
                for _et in (cs, ce):
                    edge_drifts.append(round(
                        (o_start + (_et - cs)
                         - _ramp_map_source_to_output(
                             segs, _et)) * 1000.0, 1))
                chunks.append({
                    "kind": "bed_1x",
                    "anchor_kind": r["kind"],
                    "anchor_src": round(r["t"], 3),
                    "anchor_out": round(a_out, 3),
                    "src_start": round(cs, 3),
                    "src_end": round(ce, 3),
                    "out_start": round(o_start, 3),
                    "out_end": round(o_end, 3),
                    "fade_in": 0.0, "fade_out": 0.0})
            # fix205 speed-curve mapping: chunk anchors sit
            # on Phi (source->output integral of 1/v), but
            # a long chunk still drifts at its edges
            # (montage_48 max 263.3ms).  Split any chunk
            # whose edge drift exceeds the cap at its
            # source midpoint and re-anchor on Phi, until
            # every edge is within bound or the chunk is
            # too short to split.  Cuts are hard (no fade
            # approved); halves stay 1x.
            # fix212 plan A (Aimin approved 2026-12-24):
            # recursive splitting is OFF by default.  The
            # 40ms cap made slow sections intermittent
            # (v=0.55: 94 chunks, 47ms on / 39ms off,
            # montage_50 'slow, crawling' ear verdict).
            # Kill/onset anchor chunks only, natural flow
            # inside, one gap per chunk at most; edge
            # drift may reach hundreds of ms and is
            # logged, not chased.  No boundary crossfade
            # (no-fades rule).  MONTAGE_GAME_AUDIO_SPLIT=1
            # restores the fix205/211 splitting below
            # (coexistence; both paths stay working).
            # fix211: cap 120ms -> 40ms (montage_49 edge
            # 119.3ms, Aimin heard overall drift).  A split
            # piece that does not contain the original
            # kill/onset anchor is centred on Phi (anchor
            # at its source midpoint) so its two edge
            # drifts balance at half the start-anchored
            # value; the anchor piece never moves, so kill
            # and onset instants stay exact.
            if _fix205_mapping_enabled() and os.environ.get(
                    "MONTAGE_GAME_AUDIO_SPLIT", "0") == "1":
                for _round in range(12):
                    split_any = False
                    refined = []
                    for w in chunks:
                        def _edge(src_t, w=w):
                            return abs(
                                w["out_start"]
                                + (src_t - w["src_start"])
                                - _ramp_map_source_to_output(
                                    segs, src_t))
                        if max(_edge(w["src_start"]),
                               _edge(w["src_end"])) \
                                > FIX211_CHUNK_EDGE_MAX_S \
                                and w["src_end"] \
                                - w["src_start"] >= 0.03:
                            mid = round((w["src_start"]
                                         + w["src_end"])
                                        / 2.0, 3)
                            # piece containing the original
                            # anchor keeps its placement;
                            # the other piece re-anchors
                            # its start on Phi.
                            _anch = w.get("anchor_src")
                            first = dict(w)
                            first["src_end"] = mid
                            if _anch is None or not (
                                    w["src_start"] <= _anch
                                    < mid):
                                _cmid = round(
                                    (w["src_start"] + mid)
                                    / 2.0, 3)
                                first["anchor_kind"] = "map"
                                first["anchor_src"] = \
                                    round(_cmid, 3)
                                first["anchor_out"] = round(
                                    _ramp_map_source_to_output(
                                        segs, _cmid), 3)
                                first["out_start"] = round(
                                    first["anchor_out"]
                                    - (_cmid
                                       - w["src_start"]), 3)
                            first["out_end"] = round(
                                first["out_start"]
                                + (mid - w["src_start"]), 3)
                            second = dict(w)
                            second["kind"] = "bed_1x"
                            if _anch is None or not (
                                    mid <= _anch
                                    < w["src_end"]):
                                _cmid = round(
                                    (mid + w["src_end"])
                                    / 2.0, 3)
                                second["anchor_kind"] = "map"
                                second["anchor_src"] = \
                                    round(_cmid, 3)
                                second["anchor_out"] = round(
                                    _ramp_map_source_to_output(
                                        segs, _cmid), 3)
                                second["out_start"] = round(
                                    second["anchor_out"]
                                    - (_cmid - mid), 3)
                            else:
                                second["out_start"] = round(
                                    w["out_start"]
                                    + (mid - w["src_start"]),
                                    3)
                            second["src_start"] = mid
                            second["out_end"] = round(
                                second["out_start"]
                                + (w["src_end"] - mid), 3)
                            refined += [first, second]
                            split_any = True
                        else:
                            refined.append(w)
                    chunks = refined
                    if not split_any:
                        break
                edge_drifts = []
                for w in chunks:
                    for _et in (w["src_start"], w["src_end"]):
                        edge_drifts.append(round(
                            (w["out_start"]
                             + (_et - w["src_start"])
                             - _ramp_map_source_to_output(
                                 segs, _et)) * 1000.0, 1))
            # trim overlaps (fast segments) and slot edges;
            # anchors never move.
            for prev, nxt in zip(chunks, chunks[1:]):
                if prev["out_end"] > nxt["out_start"]:
                    prev["src_end"] = round(
                        prev["src_end"]
                        - (prev["out_end"]
                           - nxt["out_start"]), 3)
                    prev["out_end"] = nxt["out_start"]
            fixed = []
            for w in chunks:
                if w["out_start"] < 0.0:
                    w["src_start"] = round(
                        w["src_start"] - w["out_start"], 3)
                    w["out_start"] = 0.0
                if w["out_end"] > slot_dur:
                    w["src_end"] = round(
                        w["src_end"]
                        - (w["out_end"] - slot_dur), 3)
                    w["out_end"] = round(slot_dur, 3)
                if w["src_end"] - w["src_start"] >= 0.015 \
                        and w["out_end"] > w["out_start"]:
                    fixed.append(w)
            # fix212: edge drift of the final pieces
            # (post-trim), whichever path produced them.
            edge_drifts = []
            for w in fixed:
                for _et in (w["src_start"], w["src_end"]):
                    edge_drifts.append(round(
                        (w["out_start"]
                         + (_et - w["src_start"])
                         - _ramp_map_source_to_output(
                             segs, _et)) * 1000.0, 1))
            if fixed and any(
                    w["anchor_kind"] == "kill"
                    for w in fixed):
                duty = sum(w["out_end"] - w["out_start"]
                           for w in fixed) / slot_dur
                # fix212 metrics: intermittency, not just
                # edge drift.  gaps = silent intervals
                # between consecutive pieces (>5ms).
                _gaps = [fixed[i + 1]["out_start"]
                         - fixed[i]["out_end"]
                         for i in range(len(fixed) - 1)]
                _gaps = [g for g in _gaps if g > 0.005]
                _pieces = [w["out_end"] - w["out_start"]
                           for w in fixed]
                info["drift"] = {
                    "kill_ms": 0.0,
                    "anchors_n": len(fixed),
                    "chunk_count": len(fixed),
                    "anchor_max_abs_ms": 0.0,
                    "chunk_edge_max_abs_ms": max(
                        (abs(d) for d in edge_drifts),
                        default=0.0),
                    "gaps_n": len(_gaps),
                    "gaps_per_s": round(
                        len(_gaps) / slot_dur, 3),
                    "gap_max_ms": round(
                        max(_gaps, default=0.0) * 1000.0, 1),
                    "shortest_piece_ms": round(
                        min(_pieces, default=0.0) * 1000.0, 1),
                    "duty": round(duty, 3)}
                info["kill_anchor_out_s"] = round(
                    kill_out, 3)
                return fixed, info
    src_start, src_end = 0.0, src_limit
    out_start = kill_out - kill_src
    out_end = out_start + src_limit
    if out_start < 0.0:
        src_start += -out_start
        out_start = 0.0
    if out_end > slot_dur:
        src_end -= out_end - slot_dur
        out_end = slot_dur
    if src_end - src_start < 0.05:
        info["fallback"] = "bed_clamped_away"
        return [], info

    def _drift_ms(src_t):
        bed_out = kill_out + (src_t - kill_src)
        vid_out = _ramp_map_source_to_output(segs, src_t)
        return round((bed_out - vid_out) * 1000.0, 1)

    drift = {"bed_start_ms": _drift_ms(src_start),
             "bed_end_ms": _drift_ms(src_end),
             "kill_ms": 0.0}
    group = []
    for _t in shot.get("group_kill_times") or []:
        _g = _to_src(_t)
        if _g is not None and src_start <= _g <= src_end:
            group.append(_drift_ms(_g))
    if group:
        drift["group_kill_ms"] = group
    info["drift"] = drift
    info["kill_anchor_out_s"] = round(kill_out, 3)
    return ([{"kind": "bed_1x",
              "anchor_src": round(kill_src, 3),
              "anchor_out": round(kill_out, 3),
              "src_start": round(src_start, 3),
              "src_end": round(src_end, 3),
              "out_start": round(out_start, 3),
              "out_end": round(out_end, 3),
              "fade_in": 0.0, "fade_out": 0.0}], info)



def _anchored_window_graph(windows, slot_dur):
    """fix189 ffmpeg graph: 1x windows onto slot silence.

    No atempo/asetrate anywhere: atrim + fade + adelay
    only, so event duration/pitch/tempo are the captured
    ones.  Fades (60ms, 40ms at partition cuts) keep
    window edges click-free against the BGM-only gaps.
    """
    n = len(windows)
    parts = ["[0:a]asplit=%d%s" % (
        n, "".join(f"[s{k}]" for k in range(n)))]
    labels = []
    for k, w in enumerate(windows):
        length = max(0.01, w["src_end"] - w["src_start"])
        # fix217: 6-decimal atrim so +-5ms zero-cross join
        # shifts are not rounded away at ms precision.
        chain = (f"[s{k}]atrim=start={w['src_start']:.6f}:"
                 f"end={w['src_end']:.6f},"
                 "asetpts=PTS-STARTPTS,aresample=48000")
        fade_in = min(w.get("fade_in") or 0.0, length / 2)
        fade_out = min(w.get("fade_out") or 0.0, length / 2)
        if fade_in > 0.001:
            chain += f",afade=t=in:st=0:d={fade_in:.3f}"
        if fade_out > 0.001:
            chain += (f",afade=t=out:"
                      f"st={length - fade_out:.3f}:"
                      f"d={fade_out:.3f}")
        delay = int(round(w["out_start"] * 1000))
        # asetpts=N/SR/TB: adelay silence is samples, but
        # the branch PTS still starts at the delay; without
        # rebuilding PTS from sample count, amix/wav muxing
        # drops the first window's delay (measured: whole
        # slot shifted by -out_start of window 0).
        chain += (f",adelay={delay}|{delay},"
                  f"asetpts=N/SR/TB[w{k}]")
        parts.append(chain)
        labels.append(f"[w{k}]")
    parts.append(
        "".join(labels)
        + f"amix=inputs={n}:duration=longest:normalize=0:"
        "dropout_transition=0,asetpts=N/SR/TB,"
        f"apad,atrim=0:{slot_dur:.3f},"
        "asetpts=PTS-STARTPTS[wout]")
    return ";".join(parts)


def _boundary_step_shift236(prev_samples, next_samples,
                            rate, prev_centre_frame,
                            next_centre_frame,
                            max_shift_frames, channels=2):
    """fix236 pure: shift a shot-boundary cut point by
    at most +-max_shift_frames to minimise the waveform
    step |next[first] - prev[last]| (max over channels),
    with a small penalty for moving far from the planned
    centre.  This is the fix217 zero-cross idea applied
    to shot boundaries: NO fade/crossfade is added
    (fix193/fix210: no fades on game audio; the anchored
    window graph's afade stays exactly as it was for the
    placements that already had it).  Returns
    (shift_frames, step_before, step_after)."""
    ch = max(1, int(channels or 1))
    prev = prev_samples or []
    nxt = next_samples or []
    best = None
    step_before = None
    for k in range(-int(max_shift_frames),
                   int(max_shift_frames) + 1):
        pi = (prev_centre_frame + k - 1) * ch
        ni = (next_centre_frame + k) * ch
        if pi < 0 or ni < 0:
            continue
        if pi + ch > len(prev) or ni + ch > len(nxt):
            continue
        step = max(abs(nxt[ni + c] - prev[pi + c])
                   for c in range(ch))
        if k == 0:
            step_before = step
        score = step + 0.02 * abs(k) / max(
            1, int(max_shift_frames))
        if best is None or score < best[0]:
            best = (score, k, step)
    if best is None:
        return 0, None, None
    return best[1], step_before, best[2]


def _shot_boundary_shifts236(warped, overlaps,
                             progress=print):
    """fix236: per-boundary cut shifts for the assembled
    game track.  Only consecutive shots whose xfade
    overlap leaves room (head/tail centre cut, fix216)
    move; the shift is bounded by overlap/2 so neither
    side overlaps the other (fix216 invariant: output
    overlap stays 0, no doubled audio) and by 5ms so
    picture sync moves at most 5ms.  Cut transitions
    (overlap floor 10ms) get +-5ms; a boundary with no
    room or unreadable audio keeps the centre cut.
    Returns ({next_shot_index: shift_s}, diag list)."""
    shifts = {}
    diag = []
    rows = list(warped or [])
    for prev, nxt in zip(rows, rows[1:]):
        idx = prev.get("index")
        if idx is None or nxt.get("index") != idx + 1:
            continue
        overlap = (overlaps[idx]
                   if idx < len(overlaps or []) else 0.0)
        max_shift = min(0.005, overlap / 2.0 - 0.0005)
        if max_shift < 0.001:
            continue
        rate = 48000
        prev_centre_t = prev["dur"] - overlap / 2.0
        next_centre_t = overlap / 2.0
        span = 2 * max_shift + 0.002
        prev_start = max(0.0, prev_centre_t - max_shift
                         - 0.001)
        next_start = max(0.0, next_centre_t - max_shift
                         - 0.001)
        prev_s = _decode_audio_f32(
            prev["path"], prev_start, span, 1.0)
        next_s = _decode_audio_f32(
            nxt["path"], next_start, span, 1.0)
        if prev_s is None or next_s is None:
            diag.append({"boundary_after_shot": idx + 1,
                         "shift_ms": 0.0,
                         "reason": "unreadable"})
            continue
        k, step0, step1 = _boundary_step_shift236(
            prev_s, next_s, rate,
            int(round((prev_centre_t - prev_start) * rate)),
            int(round((next_centre_t - next_start) * rate)),
            int(round(max_shift * rate)), channels=2)
        # assembly trims/delays are ms-quantised (atrim
        # .3f, adelay ms); round the shift to whole ms so
        # diag, applied cut and fix216 intervals agree.
        shift_s = round(round(k / rate * 1000.0) / 1000.0, 6)
        if shift_s:
            shifts[idx + 1] = shift_s
        diag.append({
            "boundary_after_shot": idx + 1,
            "shift_ms": round(shift_s * 1000.0, 3),
            "step_before": (round(step0, 4)
                            if step0 is not None else None),
            "step_after": (round(step1, 4)
                           if step1 is not None else None)})
    if diag:
        progress(
            "  [GAME_AUDIO] fix236 boundary_zero_cross "
            f"shifts={diag} (no fade added)")
    return shifts, diag


def _build_game_audio_track(shots, rendered, transitions,
                            out_wav, progress=print,
                            anchored=None):
    """fix146: assemble per-shot LoL game audio into one track
    aligned to the render timeline.  fix156: per-shot
    leveling before the final mix, anchor-missing leading
    silence trim, speed-ramp scaled to the shot slot (the
    video path scales +-10%, audio did not: slow shots
    leaked past their slot, montage_34 shot-009/010 +0.58s),
    xfade-boundary offsets mirroring the video shrink, and
    no dynamic loudnorm on the track (it ate the AI
    game/bgm ratio: measured game 5.6dB under BGM).
    Level is set by measured mean + clamped gains; the
    final mix loudnorm/limiter is the only dynamics stage.
    Returns (path, diag) or (None, diag) when no usable
    segment exists (explicit bgm_only).
    fix189: anchored 1x placement by default (event
    windows on kill/skill anchors, no atempo on slow or
    fast segments, gaps silent); anchored=False or
    MONTAGE_GAME_AUDIO_ANCHORED=0 restores the warped
    build.  Leveling/balance formulas are unchanged, but
    in anchored mode they are fed the mean over active
    window audio, not the gap-diluted track mean, so the
    fixed BGM-louder balance keeps its montage_43 meaning
    during the windows themselves."""
    entries = []
    missing_shots = []
    offset = 0.0
    _overlaps = _boundary_overlaps(
        transitions, max(0, len(shots or []) - 1))
    progress(
        "  [GAME_AUDIO] fix216 boundary_overlaps_ms="
        f"{[round(o * 1000) for o in _overlaps]}")
    for i, shot in enumerate(shots or []):
        if i >= len(rendered or []):
            break
        dur = max(0.1, _safe_float(rendered[i][1], 0.1))
        seg = _game_segment_path(shot)
        _ga0 = shot.get("game_audio") \
            if isinstance(shot, dict) else None
        # fix211: every shot without game audio gets an
        # explicit named reason in log + diag (montage_49
        # shot-001 was a silent 8/9).
        _reason = _missing_game_audio_reason(shot, seg)
        if _reason is not None:
            missing_shots.append(
                {"shot": i + 1, "reason": _reason})
            progress(
                f"  [GAME_AUDIO] shot={i + 1} "
                f"missing_reason={_reason} "
                "(BGM only for shot)")
            seg = None
        if seg:
            entries.append((i, shot, seg, dur, offset))
        overlap = _overlaps[i] if i < len(_overlaps) else 0.0
        offset += max(0.1, dur - overlap)
    total = 0.0
    if entries:
        total = max(e[4] + e[3] for e in entries)
    diag = {"shots_with_audio": len(entries),
            "shots_total": len(shots or []),
            "missing_shots": missing_shots}
    if not entries:
        progress("  [GAME_AUDIO] present=false "
                 "mode=bgm_only WARNING: no per-shot game "
                 "segment wav (LoL PID capture absent/silent)")
        return None, diag
    out_path = Path(str(out_wav))
    if anchored is None:
        anchored = _game_audio_anchored_enabled()
    # Pass 1: anchored 1x windows (fix189) or, when
    # disabled / anchor untrustworthy, warp each segment
    # exactly like the video ramp (pre-fix189).  Either
    # way the result is one slot-length wav per shot and
    # its active-audio mean is measured for leveling.
    warped = []
    _used_match_ranges = []
    _dedup_total_s = 0.0
    # fix218 speed: per-shot segment prep (sanitize scan,
    # leading-silence, duration probe, onset detection)
    # is independent per shot; run it in parallel and
    # keep placement/dedup/assembly serial in shot order
    # (identical windows, identical dedup state).
    def _prep218(_j218, _entry218):
        _i218, _shot218, _seg218, _dur218, _st218 = \
            _entry218
        _seg218, _san218 = _sanitize_game_segment(
            _seg218, out_path.with_name(
                f"{out_path.stem}_shot{_j218:02d}_clean.wav"),
            progress=progress)
        _ga218 = _shot218.get("game_audio") \
            if isinstance(_shot218, dict) else None
        _am218 = bool(isinstance(_ga218, dict)
                      and _ga218.get("anchor_missing"))
        _sil218 = _leading_silence_s(_seg218) \
            if _am218 else 0.0
        if _sil218 < 0.15:
            _sil218 = 0.0
        _src_dur218 = _audio_duration(_seg218)
        _onsets218 = []
        if anchored and _game_audio_bed_enabled():
            _onsets218 = _detect_audio_onsets(_seg218)
        return (_seg218, _sil218, _src_dur218,
                _onsets218)
    _t_prep218 = time.monotonic()
    if len(entries) > 1:
        with ThreadPoolExecutor(
                max_workers=min(4, len(entries))) as _ex218:
            _preps218 = list(_ex218.map(
                lambda _a218: _prep218(*_a218),
                enumerate(entries)))
    else:
        _preps218 = [_prep218(_j218, _e218)
                     for _j218, _e218 in
                     enumerate(entries)]
    progress(
        f"  [SPEED218] game_prep_parallel shots="
        f"{len(entries)} wall="
        f"{time.monotonic() - _t_prep218:.2f}s")
    for j, (i, shot, seg, dur, start) in enumerate(entries):
        # fix190: repair capture-garbage bursts before
        # placement/leveling so mean/peak measurements and
        # the mix never see full-scale noise (montage_43
        # crackle at 45.502/45.596/48.636s).
        seg, silence, src_dur, _onsets_pre218 = \
            _preps218[j]
        ramp = shot.get("speed_ramp") or {}
        # fix156: same target scaling as _render_shot_base
        # (_ramp_segments(ramp, total_dur, target_dur)).
        segs = _ramp_segments(ramp, src_dur, dur) \
            if isinstance(ramp, dict) else []
        if not segs:
            segs = [{"start": 0.0,
                     "end": src_dur or dur, "speed": 1.0}]
        windows, win_info = ([], {"fallback": "disabled"})
        _onsets = []
        if anchored and _game_audio_bed_enabled():
            # fix193: full-shot 1x bed anchored at kill
            # (Aimin form; no fades, continuous, bed only).
            _onsets = _onsets_pre218
            windows, win_info = _game_audio_bed_window(
                shot, src_dur, dur, segs, anchors=_onsets)
            if not windows:
                progress(
                    f"  [GAME_AUDIO] shot={i + 1} bed "
                    f"fallback=windows "
                    f"reason={win_info.get('fallback')}")
                windows, win_info = \
                    _anchored_game_windows(
                        shot, src_dur, dur, segs)
        elif anchored:
            windows, win_info = _anchored_game_windows(
                shot, src_dur, dur, segs)
        if windows and _fix205_mapping_enabled():
            # fix205: same match-time audio never plays
            # twice across overlapping shot windows.
            _ga216 = shot.get("game_audio") \
                if isinstance(shot, dict) else None
            _origin216 = _safe_float(
                _ga216.get("capture_origin_match_s")) \
                if isinstance(_ga216, dict) else None
            _cand216 = 0.0
            _base216 = _origin216 if _origin216 is not None \
                else _safe_float(shot.get("start")) \
                if isinstance(shot, dict) else None
            if _base216 is not None:
                for _w216 in windows:
                    for _ulo, _uhi in _used_match_ranges:
                        _cand216 += max(0.0, min(
                            _base216 + _w216["src_end"], _uhi)
                            - max(_base216
                                  + _w216["src_start"], _ulo))
            windows, _dd, _used_match_ranges = \
                _dedup_audio_windows(
                    windows,
                    shot.get("start")
                    if isinstance(shot, dict) else None,
                    _used_match_ranges,
                    capture_origin=_origin216)
            progress(
                f"  [GAME_AUDIO] shot={i + 1} fix216 "
                f"capture_origin_match_s={_origin216} "
                f"source_overlap_candidate_s="
                f"{round(_cand216, 3)} dedup_s={_dd}")
            if _cand216 > 0.05 and _dd == 0:
                progress(
                    f"  [GAME_AUDIO] WARNING shot={i + 1} "
                    "fix216 source overlap >50ms but "
                    "dedup=0 (origin mismatch?)")
            if _dd > 0:
                _dedup_total_s += _dd
                progress(
                    f"  [GAME_AUDIO] shot={i + 1} "
                    f"fix205 dedup_s={_dd} "
                    f"outside_window_events="
                    f"{win_info.get('outside_window_events', 0)}")
        # fix217: zero-cross chunk joins (no fade) after
        # dedup, then gap/duty/shortest metrics for every
        # placement (single bed/anchored lacked them).
        _zc217 = {"joins_n": 0, "adjusted_n": 0,
                  "max_abs_shift_ms": 0.0, "shifts_ms": []}
        if windows:
            windows, _zc217 = \
                _apply_zero_cross_chunk_joins(
                    windows, seg, dur)
        _chunk217 = _chunk_gap_metrics(windows, dur)
        progress(
            f"  [GAME_AUDIO] shot={i + 1} fix217 "
            f"chunk_metrics={_chunk217} "
            f"zero_cross={_zc217}")
        # fix214: log dedup bypass reason per shot
        # (montage_51 7-8s doubled-audio measurement:
        # bed_1x, dedup_total=0, autocorr weak; cause
        # unconfirmed, so log-only, no behaviour change).
        _dd_reason = (
            "applied" if windows
            and _fix205_mapping_enabled()
            and isinstance(shot, dict)
            and shot.get("start") is not None
            else "no_windows" if not windows
            else "mapping_disabled"
            if not _fix205_mapping_enabled()
            else "shot_start_missing")
        progress(
            f"  [GAME_AUDIO] shot={i + 1} "
            f"dedup_bypass={_dd_reason} "
            f"placement_windows={len(windows)}")
        if windows and win_info.get("drift"):
            # fix212: intermittency metrics per shot.
            progress(
                f"  [GAME_AUDIO] shot={i + 1} "
                f"drift={win_info['drift']}")
        if windows:
            placement = (windows[0]["kind"]
                         if windows[0]["kind"] in (
                             "passthrough_1x", "bed_1x")
                         else "anchored_1x")
            fc = _anchored_window_graph(windows, dur)
        elif _fix205_mapping_enabled() and \
                win_info.get("fallback") is None and \
                anchored and _game_audio_bed_enabled():
            # fix205: every window was a duplicate of an
            # earlier shot; this shot is BGM-only by
            # dedup, not a placement failure.
            placement = "bed_1x"
            fc = (f"[0:a]atrim=start=0:end=0.01,"
                  "asetpts=PTS-STARTPTS,aresample=48000,"
                  f"apad,atrim=0:{dur:.3f},"
                  "asetpts=PTS-STARTPTS[wout]")
        else:
            placement = "warped"
            if anchored:
                progress(
                    f"  [GAME_AUDIO] shot={i + 1} anchored "
                    f"fallback=warped "
                    f"reason={win_info.get('fallback')}")
            parts, sub = [], []
            for k, sg in enumerate(segs):
                parts.append(
                    f"[0:a]atrim="
                    f"start={sg['start'] + silence:.3f}:"
                    f"end={sg['end'] + silence:.3f},"
                    "asetpts=PTS-STARTPTS,aresample=48000,"
                    f"{_atempo_chain(sg['speed'])}[g{k}]")
                sub.append(f"[g{k}]")
            parts.append(
                "".join(sub)
                + f"concat=n={len(sub)}:v=0:a=1[wout]")
            fc = ";".join(parts)
        wpath = out_path.with_name(
            f"{out_path.stem}_shot{j:02d}.wav")
        with _fc_args(fc) as fc_args:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", seg, *fc_args, "-map", "[wout]",
                  "-c:a", "pcm_f32le", str(wpath)])
        wdur = _audio_duration(wpath)
        slot_mean_db = _audio_mean_db(wpath)
        if windows:
            active_dur = sum(
                w["src_end"] - w["src_start"]
                for w in windows)
        else:
            active_dur = min(dur, wdur or dur)
        # fix189: leveling compares active window audio;
        # the slot mean is diluted by BGM-only gaps and
        # would boost windows past the fixed balance.
        mean_db = slot_mean_db
        duty = (active_dur / dur) if dur > 0 else 1.0
        if mean_db is not None and 0.0 < duty < 1.0:
            mean_db = round(
                mean_db - 10.0 * math.log10(duty), 2)
        warped.append({
            "index": i, "shot": shot, "path": wpath,
            "dur": dur, "start": start, "mean_db": mean_db,
            "slot_mean_db": slot_mean_db,
            "placement": placement, "windows": windows,
            "chunk_metrics": _chunk217,
            "zero_cross": _zc217,
            "onsets_n": len(_onsets),
            "fallback": win_info.get("fallback"),
            "drift": win_info.get("drift"),
            "active_dur": round(active_dur, 3),
            "warped_dur": wdur, "silence_trim_s": silence,
            "overflow_ms": round(
                max(0.0, (wdur or 0.0) - dur) * 1000.0, 1)})
    means = sorted(w["mean_db"] for w in warped
                   if w["mean_db"] is not None)
    reference = means[len(means) // 2] if means else None
    # Pass 2: leveling gain, slot fit (trim/fade at the slot
    # boundary, never leak into the next shot), placement.
    # fix236: boundary cut points move <=5ms to the
    # smallest waveform step (zero-cross class, no fade).
    _bshifts236, _bdiag236 = _shot_boundary_shifts236(
        warped, _overlaps, progress=progress)
    diag["fix236_boundary_shifts"] = _bdiag236
    inputs, parts, labels = [], [], []
    for j, w in enumerate(warped):
        gain = _leveling_gain_db(w["mean_db"], reference)
        w["leveling_gain_db"] = round(gain, 2)
        # fix193: no fades on game audio (Aimin).  Bed
        # placement is continuous; slot-edge fades were
        # part of the humming entry.  Legacy placements
        # keep their click guard.
        fade = 0.0  # fix210: no fades on any placement
        inputs += ["-i", str(w["path"])]
        # fix205 cut centre: during an xfade overlap both
        # shots' game audio used to play (0.04-0.15s
        # double).  Previous shot ends and next starts at
        # the overlap centre; hard cut, no fade.
        _head = _tail = 0.0
        if _fix205_mapping_enabled():
            # fix216: centre cut ALL placements (anchored/
            # warped previously overlapped the neighbour
            # bed at full level, amix normalize=0).
            if w["index"] > 0 and w["index"] - 1 < len(_overlaps):
                _head = _overlaps[w["index"] - 1] / 2.0
            if w["index"] < len(_overlaps):
                _tail = _overlaps[w["index"]] / 2.0
            # fix236: both sides of a boundary move by the
            # same shift, so contiguity (fix216) is kept.
            _head = max(0.0, _head + _bshifts236.get(
                w["index"], 0.0))
            _tail = max(0.0, _tail - _bshifts236.get(
                w["index"] + 1, 0.0))
        w["cut_head_s"] = round(_head, 3)
        w["cut_tail_s"] = round(_tail, 3)
        _chain = (f"[{j}:a]aresample=48000,"
                  f"volume={gain:.2f}dB,"
                  f"apad,atrim=start={_head:.3f}:"
                  f"end={w['dur'] - _tail:.3f},"
                  "asetpts=PTS-STARTPTS,")
        if fade > 0.001:
            _chain += (f"afade=t=in:st=0:d={fade:.3f},"
                       f"afade=t=out:"
                       f"st={max(0.0, w['dur'] - fade):.3f}:"
                       f"d={fade:.3f},")
        _delay_ms = int(round(
            (w['start'] + w.get('cut_head_s', 0.0)) * 1000))
        _chain += (f"adelay={_delay_ms}|{_delay_ms}[gt{j}]")
        parts.append(_chain)
        labels.append(f"[gt{j}]")
        progress(
            f"  [GAME_AUDIO] shot={w['index'] + 1} "
            f"offset_s={w['start']:.3f} slot_s={w['dur']:.3f} "
            f"warped_s={w['warped_dur']} "
            f"overflow_ms={w['overflow_ms']} "
            f"silence_trim_s={w['silence_trim_s']} "
            f"mean_db={w['mean_db']} "
            f"leveling_gain_db={w['leveling_gain_db']} "
            f"placement={w['placement']} "
            f"onsets_n={w.get('onsets_n')} "
            f"windows={[(x['kind'], x['anchor_out']) for x in w['windows']]} "
            f"drift_ms={w.get('drift')}")
    _intervals216 = sorted(
        (w["start"] + w["cut_head_s"],
         w["start"] + w["dur"] - w["cut_tail_s"],
         w["index"] + 1, w["placement"]) for w in warped)
    _max_ov216 = 0.0
    for _a216, _b216 in zip(_intervals216,
                            _intervals216[1:]):
        _max_ov216 = max(_max_ov216, _a216[1] - _b216[0])
    progress(
        "  [GAME_AUDIO] fix216 output_overlap_max_ms="
        f"{round(_max_ov216 * 1000, 1)} "
        f"intervals={_intervals216}")
    if _max_ov216 > 0.001:
        raise RuntimeError(
            "fix216 game-audio output overlap "
            f"{_max_ov216 * 1000:.1f}ms > 1ms; "
            "refusing doubled game audio")
    diag["fix216_output_overlap_max_ms"] = round(
        _max_ov216 * 1000, 1)
    diag["fix216_boundary_overlaps_ms"] = [
        round(o * 1000) for o in _overlaps]
    parts.append(
        "".join(labels)
        + f"amix=inputs={len(labels)}:duration=longest:"
        "normalize=0,"
        f"apad,atrim=0:{total:.3f}[gout]")
    _raw = out_path.with_name(out_path.stem + "_raw.wav")
    with _fc_args(";".join(parts)) as fc_args:
        _run([FFMPEG, "-y", "-hide_banner", "-nostats",
              *inputs, *fc_args, "-map", "[gout]",
              "-c:a", "pcm_f32le", str(_raw)])
    # Overall pre-gain to mean -20dB (float WAV: peaks may
    # exceed 0dBFS here, the final limiter catches them;
    # no dynamic loudnorm on the track any more).
    _raw_mean, _raw_peak = _audio_mean_peak_db(_raw)
    # fix189: pre-gain targets active window audio at
    # -20dB mean (same level the warped track had during
    # sound); gap silence must not inflate the gain.
    _duty = 1.0
    if total > 0:
        _duty = max(0.02, min(1.0, sum(
            w["active_dur"] for w in warped) / total))
    _raw_active_mean = _raw_mean
    if _raw_mean is not None and _duty < 1.0:
        _raw_active_mean = round(
            _raw_mean - 10.0 * math.log10(_duty), 2)
    _gain = 0.0
    if _raw_active_mean is not None:
        # fix191: cap the boost at +6dB.  The old code
        # raised the whole game track to -20dB mean
        # (montage_43: +23.5dB, capture noise included);
        # Aimin: lower the BGM to the game level instead
        # of boosting the game audio up to the BGM.
        # fix210: attenuation only, never amplify game audio.
        _gain = max(-24.0, min(0.0,
                               -20.0 - _raw_active_mean))
    # fix190: mean-only gain let montage_43 bursts reach
    # +19.8dBFS into the mix.  Cap so the track peak
    # stays at or below -3dBFS (sanitize runs first, so
    # this only trims genuinely hot tracks).
    if _raw_peak is not None:
        _gain = min(_gain, -3.0 - _raw_peak)
    _run([FFMPEG, "-y", "-hide_banner", "-nostats",
          "-i", str(_raw), "-af",
          f"volume={_gain:.2f}dB,aresample=48000",
          "-c:a", "pcm_f32le", str(out_path)])
    diag["fix205_dedup_s"] = round(_dedup_total_s, 3)
    diag["raw_mean_db"] = _raw_mean
    diag["pre_gain_db"] = round(_gain, 2)
    _placements = {w["placement"] for w in warped}
    diag["placement_mode"] = (
        _placements.pop() if len(_placements) == 1
        else "mixed")
    diag["active_duty"] = round(_duty, 3)
    diag["leveling"] = [
        {"shot": w["index"] + 1, "mean_db": w["mean_db"],
         "gain_db": w["leveling_gain_db"],
         "offset_s": round(w["start"], 3),
         "silence_trim_s": w["silence_trim_s"],
         "overflow_ms": w["overflow_ms"],
         "placement": w["placement"],
         "onsets_n": w.get("onsets_n"),
         "fallback": w["fallback"],
         "chunk_metrics": w.get("chunk_metrics"),
         "zero_cross": w.get("zero_cross"),
         "windows": w["windows"]}
        for w in warped]
    # fix217 aggregate chunk intermittency across shots.
    _cms217 = [w.get("chunk_metrics") or {}
               for w in warped]
    diag["fix217_chunk_metrics"] = {
        "duty_min": min((c.get("duty", 1.0)
                         for c in _cms217), default=None),
        "gap_max_ms_max": max(
            (c.get("gap_max_ms", 0.0) for c in _cms217),
            default=None),
        "shortest_piece_ms_min": min(
            (c.get("shortest_piece_ms", 0.0)
             for c in _cms217), default=None),
        "gaps_total_n": sum(c.get("gaps_n", 0)
                            for c in _cms217),
        "zero_cross_adjusted_total": sum(
            (w.get("zero_cross") or {}).get(
                "adjusted_n", 0) for w in warped),
        "zero_cross_joins_total": sum(
            (w.get("zero_cross") or {}).get(
                "joins_n", 0) for w in warped),
    }
    progress(
        "  [GAME_AUDIO] fix217 chunk_metrics_agg="
        f"{diag['fix217_chunk_metrics']}")
    mean_db = _audio_mean_db(out_path)
    # fix189: balance input on the active-audio basis
    # (see _mix_bgm_with_game_audio); mean_db stays the
    # honest whole-track measurement.
    active_mean_db = mean_db
    if mean_db is not None and _duty < 1.0:
        active_mean_db = round(
            mean_db - 10.0 * math.log10(_duty), 2)
    diag.update(track=str(out_path), mean_db=mean_db,
                active_mean_db=active_mean_db,
                duration=round(total, 3))
    # fix211: audibility floor warn (log only, no boost,
    # no stop).  Verifies Aimin's own volume raise shows
    # up in recorded levels on the next filming.
    diag["audibility_floor_db"] = \
        FIX211_AUDIBILITY_FLOOR_DB
    diag["audibility_warn"] = _audibility_warn(
        active_mean_db)
    if diag["audibility_warn"]:
        progress(
            "  [GAME_AUDIO] WARNING audibility "
            f"active_mean_db={active_mean_db} below "
            f"floor_db={FIX211_AUDIBILITY_FLOOR_DB} "
            "(game audio may be inaudible; not boosted, "
            "generation continues)")
    _tp = _true_peak_dbtp(out_path)
    diag["game_track_true_peak_dbtp"] = _tp
    progress(
        f"  [GAME_AUDIO] fix205 dedup_total_s="
        f"{_dedup_total_s:.3f} game_true_peak_dbtp={_tp}")
    progress(
        f"  [GAME_AUDIO] track built shots="
        f"{len(entries)}/{len(shots or [])} "
        f"mean_db={mean_db} "
        f"active_mean_db={active_mean_db} "
        f"placement={diag['placement_mode']} "
        f"duty={_duty:.2f} pre_gain_db={_gain:.1f} "
        f"reference_mean_db={reference} "
        f"duration={total:.2f}s")
    return str(out_path), diag



def _game_track_cache_key(shots, rendered, transitions):
    """fix153: identity of everything the assembled game
    track depends on (segment files + speed ramps +
    rendered durations + xfade overlaps)."""
    parts = []
    for i, shot in enumerate(shots or []):
        seg = _game_segment_path(shot) \
            if isinstance(shot, dict) else None
        stat = None
        if seg:
            try:
                _st = os.stat(seg)
                stat = (_st.st_mtime_ns, _st.st_size)
            except OSError:
                stat = None
        dur = None
        if i < len(rendered or []):
            dur = round(_safe_float(rendered[i][1], 0.0), 3)
        _ga = shot.get("game_audio") \
            if isinstance(shot, dict) else None
        parts.append((
            seg, stat, dur,
            bool(isinstance(_ga, dict)
                 and _ga.get("anchor_missing")),
            # fix189: anchored windows depend on the mode
            # switch and the anchor fields, not only ramp
            _game_audio_anchored_enabled(),
            json.dumps(
                ({k: shot.get(k) for k in (
                    "start", "anchor_time", "kill_time",
                    "pre_kill_seconds", "group_kill_times",
                    "ai_skill_cast_time", "skill_cast_time",
                    "speed_ramp")}
                 if isinstance(shot, dict) else None),
                sort_keys=True, default=str)))
    trans = []
    for _t in transitions or []:
        if isinstance(_t, (list, tuple)):
            trans.append(tuple(
                round(_safe_float(x, 0.0), 3)
                if isinstance(x, (int, float)) else str(x)
                for x in _t))
        else:
            trans.append(str(_t))
    return ("fix236-audio-boundary-zc", tuple(parts),
            tuple(trans))


_GAME_TRACK_CACHE_LOCK218 = threading.Lock()


def _build_game_audio_track_cached(cache, shots, rendered,
                                   transitions, out_wav,
                                   progress=print):
    """fix153: reuse the assembled game track across
    render rounds (montage_33 rebuilt the identical
    9/10, mean -20.1dB track 3x).  Cache lives for one
    render_final_mp4 call; key covers segment identity,
    durations and transitions, so a changed shot or
    segment rebuilds."""
    if not isinstance(cache, dict):
        return _build_game_audio_track(
            shots, rendered, transitions, out_wav,
            progress=progress)
    key = _game_track_cache_key(shots, rendered, transitions)
    with _GAME_TRACK_CACHE_LOCK218:
        hit = cache.get(key)
    if hit is not None:
        path, diag = hit
        if path is None or Path(str(path)).is_file():
            progress(
                "  [GAME_AUDIO] track cache reuse "
                f"shots={diag.get('shots_with_audio')}/"
                f"{diag.get('shots_total')} "
                f"mean_db={diag.get('mean_db')}")
            return path, dict(diag)
    path, diag = _build_game_audio_track(
        shots, rendered, transitions, out_wav,
        progress=progress)
    with _GAME_TRACK_CACHE_LOCK218:
        cache[key] = (path, dict(diag))
    return path, diag


def _mix_bgm_with_game_audio(video_with_game, audio_file,
                              out_mp4, cfg, music, progress=print,
                              game_track=None):
    cfg = _sanitize_cfg(cfg)
    progress = _wrap_progress(progress)
    if not isinstance(music, dict):
        music = {}
    m_start = max(0.0, _safe_float(music.get("start"), 0.0))
    m_dur = max(0.1, min(3600.0,
                _safe_float(music.get("duration"), 0.1)))
    bgm_vol = cfg["bgm_volume"]
    game_vol = cfg["game_volume"]
    vid_info = _probe_video_info(video_with_game)
    vid_dur = vid_info["duration"] if vid_info else 0.0
    src_dur = _audio_duration(audio_file)
    if src_dur > 0 and m_start >= src_dur:
        # 開始位置が音楽の終端以降だと atrim が空になり、
        # 空ファイルが「成功」として返ってしまう
        progress(
            f"  [WARN] 音楽開始位置 {m_start:.1f}s が"
            f"音楽長 {src_dur:.1f}s 以降のため末尾に寄せます")
        m_start = max(0.0, src_dur - m_dur)
    effective_bgm = min(m_dur, max(0.1, src_dur - m_start))
    if effective_bgm < vid_dur - 0.1:
        progress(
            f"  [WARN] 音楽({effective_bgm:.2f}s)が映像"
            f"({vid_dur:.2f}s)より短い → "
            f"映像を{effective_bgm:.2f}sに切り詰めます")
    # fix210: BGM head/tail fades prohibited (Aimin); hard
    # start/end at the AI-chosen music segment.
    # 元映像に音声が無い場合 [0:a] 参照で落ちるため分岐する
    # (録画に音声が無い/placeholderのみ等)。
    # fix146: game audio arrives as the assembled per-shot
    # track (input 2); the joined video is video-only by
    # design and must never be the presence check (montage_32
    # present=false bug).  Recording/dor audio embedded in
    # the video remains the fallback path.
    # fix153: game_track is an audio-only wav; the video
    # probe (_has_audio) always returned False for it.
    _track_ok = bool(game_track) and _has_audio_stream(game_track)
    game_has_audio = _track_ok or _has_audio(video_with_game)
    _game_input = "2:a:0" if _track_ok else "0:a:0"
    # fix216: exactly one game-audio source in final mix;
    # assembled track present => clip audio never mapped.
    progress(
        f"  [GAME_AUDIO] fix216 game_input={_game_input} "
        f"track_ok={_track_ok} single_source=true")
    _ga = cfg.get("game_audio_diag") or {}
    _ga_mode = _ga.get("mode") or (
        "dor_sync" if game_has_audio else "bgm_only")
    if not game_has_audio:
        _ga_mode = "bgm_only"
    progress(
        f"  [GAME_AUDIO] present={str(game_has_audio).lower()} "
        f"mode={_ga_mode} pid={_ga.get('pid')} "
        f"lufs={_ga.get('lufs_target')} "
        f"mean_db={_ga.get('mean_db')} "
        f"audio_sync_offset_ms="
        f"{_ga.get('audio_sync_offset_ms')} "
        f"wall_minus_game_ms={_ga.get('wall_minus_game_ms')} "
        f"shots_with_audio={_ga.get('shots_with_audio')}/"
        f"{_ga.get('shots_total')} "
        f"source={game_track if _track_ok else video_with_game}"
        + ("" if game_has_audio else
           " WARNING: game audio absent, BGM only"))
    # fix161: fixed balance, no ducking (Aimin).  BGM
    # slightly lowered, game raised from montage_34, BGM
    # still louder: target game mean = BGM-6.5dB (AI ratio
    # capped +-0.5dB), bgm_cut <=1dB, TP limiter -1.5dB.
    _bgm_eff_vol = bgm_vol
    _game_eff_vol = game_vol
    if game_has_audio:
        _game_mean = _audio_mean_db(
            game_track if _track_ok else video_with_game)
        # fix189: anchored track mean is diluted by
        # BGM-only gaps; feeding it to the unchanged
        # fixed-balance formula would boost the windows
        # themselves past BGM.  Use the active-window
        # mean the track build measured instead.
        # fix211: bed_1x included via _game_mean_basis.
        _mean_basis = _game_mean_basis(
            _ga.get("placement_mode"),
            _ga.get("active_mean_db")) if _track_ok \
            else "track"
        if _mean_basis == "active_windows":
            _game_mean = _safe_float(
                _ga.get("active_mean_db"))
        _bgm_mean = _audio_segment_mean_db(
            audio_file, m_start, m_dur)
        _bal = _game_balance(_game_mean, _bgm_mean,
                             game_vol, bgm_vol,
                             game_max_db=_audio_peak_db(
                                 game_track if _track_ok
                                 else video_with_game))
        _bgm_eff_vol = bgm_vol * 10 ** (
            -_bal["bgm_cut_db"] / 20.0)
        _game_eff_vol = game_vol * 10 ** (
            _bal["game_extra_gain_db"] / 20.0)
        # fix196: if Windows volume was raised for this
        # capture only (Aimin permission, restored after),
        # attenuate the game track by the same dB so the
        # final game level stays at the montage_45 level he
        # called just right.  Compensation only ever cuts.
        try:
            _cap_comp_db = max(-12.0, min(0.0, float(
                os.environ.get(
                    "MONTAGE_GAME_CAPTURE_COMP_DB", 0))))
        except Exception as _exc:
            _except_log("game_capture_comp_db_parse", _exc,
                        progress, once=True)
            _cap_comp_db = 0.0
        if _cap_comp_db:
            _game_eff_vol *= 10 ** (_cap_comp_db / 20.0)
            progress(
                "  [GAME_AUDIO] capture volume compensation "
                f"{_cap_comp_db:.2f}dB (final game level "
                "unchanged)")
        progress(
            "  [GAME_AUDIO] balance "
            f"game_mean_db={_game_mean} "
            f"bgm_mean_db={_bgm_mean} "
            f"ai_ratio_db={_bal['ratio_db']} "
            f"target_game_minus_bgm_db="
            f"{_bal['target_offset_db']} "
            f"achieved_game_minus_bgm_db="
            f"{_bal.get('achieved_offset_db')} "
            f"bgm_cut_db={_bal['bgm_cut_db']} "
            f"game_boost_db={_bal.get('game_boost_db')} "
            f"game_peak_db={_bal.get('game_peak_db')} "
            f"ducking=none_fixed "
            f"game_extra_gain_db={_bal['game_extra_gain_db']} "
            f"mean_basis={_mean_basis} "
            f"audibility_warn={_ga.get('audibility_warn')} "
            f"missing_shots={_ga.get('missing_shots')} "
            f"placement={_ga.get('placement_mode')} "
            f"game_volume={game_vol}->{_game_eff_vol:.3f} "
            f"bgm_volume={bgm_vol}->{_bgm_eff_vol:.3f}")
    _anorm = ("aresample=48000,"
              "aformat=sample_fmts=fltp:channel_layouts=stereo")
    # fix230: LUFS target actually executed (was record-only
    # lufs_target=None).  Default -16 LUFS, cfg/env override.
    _lufs_target = _safe_float(cfg.get("audio_lufs_target"))
    if _lufs_target is None:
        try:
            _lufs_target = float(os.environ.get(
                "MONTAGE_LUFS_TARGET", -16.0))
        except (TypeError, ValueError):
            _lufs_target = -16.0
    _lufs_target = max(-24.0, min(-10.0, _lufs_target))

    def _build_fc(bgm_eff, game_eff, limiter_limit=0.841):
        if game_has_audio:
            return (
                f"[1:a]atrim=start={m_start:.3f}:"
                f"duration={m_dur:.3f},"
                f"asetpts=PTS-STARTPTS,{_anorm},"
                f"{_skill_audio_volume_filter(cfg, round(bgm_eff, 4))}[bgm];"
                f"[{_game_input}]{_anorm},"
                # fix161: fixed balance only, no sidechain
                # ducking / asplit (Aimin).
                f"volume={game_eff:.4f}[game];"
                f"[bgm][game]amix=inputs=2:duration=longest:"
                # fix156: normalize=0; fix190 ceiling before
                # dynamics; fix191 no master loudness raise.
                f"normalize=0:dropout_transition=0,"
                "alimiter=limit=0.891:level=0:latency=1,"
                + ("alimiter=limit=0.841:level=0:latency=1,"
                   if abs(limiter_limit - 0.841) < 1e-9 else
                   f"alimiter=limit={limiter_limit:.3f}:"
                   "level=0:latency=1,")
                + "aresample=48000,"
                f"atrim=0:{max(vid_dur, m_dur):.3f}[aout]")
        return (
            f"[1:a]atrim=start={m_start:.3f}:"
            f"duration={m_dur:.3f},"
            f"asetpts=PTS-STARTPTS,{_anorm},"
            f"{_skill_audio_volume_filter(cfg, bgm_vol)}[aout]")

    fc = _build_fc(_bgm_eff_vol, _game_eff_vol)
    out_path = Path(str(out_mp4)) if out_mp4 else Path(
        "montage.mp4")
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # ffmpeg 側のエラー/代替名リトライに任せる

    def _attempt(dest, fc_text=None):
        with _fc_args(fc_text or fc) as fc_args:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(video_with_game),
                  "-i", str(audio_file),
                  *(["-i", str(game_track)] if _track_ok
                    else []), *fc_args,
                  "-map", "0:v:0", "-map", "[aout]",
                  "-c:v", "copy",
                  # fix218: final AAC 192k -> 320k.  The
                  # game stem is float32 WAV and BGM is
                  # already lossy; 192k added a second
                  # audible generation on top of the
                  # +19dB-class game boost.  320k is the
                  # last encode only (intermediates keep
                  # 192k; they are discarded when the
                  # assembled track is present).
                  "-c:a", "aac", "-b:a", "320k",
                  "-shortest", "-movflags", "+faststart",
                  str(dest)])
        # 空/壊れた出力が成功扱いになっていないか確認する
        _info = _probe_video_info(dest)
        if not _info or _info.get("duration", 0) <= 0.05:
            raise RuntimeError("BGMミックス結果が空でした")

    def _copy_video_only():
        if _is_same_path(video_with_game, out_path):
            return str(out_path)
        shutil.copyfile(str(video_with_game), str(out_path))
        return str(out_path)

    try:
        _attempt(out_path)
        # fix230: measure integrated LUFS of the finished
        # mix; shortfall -> remix (max 2) splitting the
        # correction between game gain and BGM cut, peak
        # ceiling via up to 2dB extra limiter, then a
        # named warning if still short.  No ducking, no
        # uniform master raise.
        if game_has_audio:
            _bgm_cur, _game_cur = _bgm_eff_vol, _game_eff_vol
            _game_gain_total236 = 0.0
            _bounds236 = [
                _e236.get("offset_s")
                for _e236 in (_ga.get("leveling") or [])
                if isinstance(_e236, dict)
                and _safe_float(_e236.get("offset_s"))
                is not None][1:]
            for _remix in range(3):
                _measured, _tp_now = _loudness_measure(
                    out_path)
                # fix236: never raise a crackling mix to
                # chase LUFS.  Measure the current mix
                # (proxy indicators, audio_qa236) only
                # when a raise is on the table.
                _crackle236 = False
                if (_measured is not None
                        and _lufs_target - _measured > 0.5
                        and _remix < 2):
                    try:
                        from .audio_qa236 import (
                            analyze_file as _qa236)
                        _qa_rep236 = _qa236(
                            out_path,
                            boundaries_s=_bounds236,
                            ffmpeg=FFMPEG,
                            true_peak_dbtp=_tp_now)
                        _crackle236 = bool(_qa_rep236.get(
                            "crackle_detected"))
                        progress(
                            "  [AUDIO-QA236] pre-remix "
                            f"attempt={_remix} crackle="
                            f"{_crackle236} warnings="
                            f"{[w['name'] for w in _qa_rep236.get('warnings') or []]}")
                    except Exception as _qa_exc236:
                        progress(
                            "  [AUDIO-QA236] pre-remix "
                            "measure failed "
                            f"({type(_qa_exc236).__name__}: "
                            f"{_qa_exc236}); raise blocked "
                            "safe-side")
                        _crackle236 = True
                _adj = _lufs_remix_adjust(
                    _measured, _lufs_target, _tp_now,
                    bgm_cut_available_db=(
                        20.0 * math.log10(
                            bgm_vol / _bgm_cur)
                        if _bgm_cur > 0 else 0.0),
                    max_game_gain_db=min(
                        FIX236_LUFS_MAX_GAME_GAIN_DB_PER_REMIX,
                        max(0.0,
                            FIX236_LUFS_MAX_GAME_GAIN_DB_TOTAL
                            - _game_gain_total236)),
                    max_limiter_extra_db=(
                        FIX236_LUFS_MAX_LIMITER_EXTRA_DB),
                    crackle_detected=_crackle236)
                progress(
                    "  [LUFS] fix230 "
                    f"attempt={_remix} measured={_measured} "
                    f"target={_lufs_target} "
                    f"true_peak_dbtp={_tp_now} adjust={_adj}")
                if _adj is None or _adj["done"]:
                    break
                if _adj.get("blocked_crackle"):
                    progress(
                        "  [LUFS-WARN] "
                        "lufs_raise_blocked_crackle236 "
                        f"measured={_measured} "
                        f"target={_lufs_target} (crackle "
                        "proxy detected; not raising, "
                        "ear check required)")
                    _degraded222(
                        "lufs_raise_blocked_crackle236",
                        f"measured={_measured} "
                        f"target={_lufs_target}", progress)
                    break
                if _remix >= 2:
                    progress(
                        "  [LUFS-WARN] lufs_target_unreached "
                        f"measured={_measured} "
                        f"target={_lufs_target} after 2 "
                        "remixes (peak ceiling / caps)")
                    _degraded222(
                        "lufs_target_unreached",
                        f"measured={_measured} "
                        f"target={_lufs_target}", progress)
                    break
                _game_gain_total236 += max(
                    0.0, _adj["game_gain_db"])
                _game_cur *= 10 ** (
                    _adj["game_gain_db"] / 20.0)
                # BGM cut delta: negative raises BGM back
                # toward (never above) its uncut level.
                _bgm_cur = min(
                    bgm_vol, _bgm_cur * 10 ** (
                        -_adj["bgm_cut_delta_db"] / 20.0))
                _limit = 0.841 * 10 ** (
                    -_adj["limiter_extra_db"] / 20.0)
                _tmp_out = out_path.with_name(
                    out_path.stem + ".remix" + out_path.suffix)
                _attempt(_tmp_out, _build_fc(
                    _bgm_cur, _game_cur, _limit))
                _tmp_out.replace(out_path)
            _bgm_eff_vol, _game_eff_vol = _bgm_cur, _game_cur
        # fix205: post-AAC true peak, target <=-1.0dBTP
        # (limiter ceiling is -1.5dB; this proves it).
        progress(
            "  [AUDIO-FORMAT] fix218 capture=s16le/48000/"
            "stereo (WASAPI process loopback requested "
            "PCM16) segment=s16le stem=pcm_f32le/48000 "
            "resample=aresample48000(default swr) "
            "final=aac320k/48000")
        _final_tp217 = _true_peak_dbtp(out_path)
        progress(
            "  [GAME_AUDIO] fix205 final_true_peak_dbtp="
            f"{_final_tp217}")
        progress(
            "  [GAME_AUDIO] fix216 final_mean_db="
            f"{_audio_mean_db(out_path)} "
            f"final_peak_db={_audio_peak_db(out_path)}")
        # fix217 limiter action proxy (montage_54 howling
        # candidate: boosted game + BGM sum into dual
        # alimiter, no gain-reduction log existed).
        # Decode the gained stems as amix summed them and
        # measure ceiling hits / overshoot.  Log only:
        # levels, ceilings and chain are unchanged, and a
        # measurement failure never fails the mix.
        if game_has_audio:
            try:
                _proxy_dur = max(vid_dur, m_dur)
                _bgm_s = _decode_audio_f32(
                    audio_file, m_start, _proxy_dur,
                    round(_bgm_eff_vol, 4))
                _game_s = _decode_audio_f32(
                    game_track if _track_ok
                    else video_with_game,
                    0.0, _proxy_dur, _game_eff_vol)
                _proxy = _limiter_proxy_stats(
                    _bgm_s, _game_s) \
                    if _bgm_s is not None \
                    and _game_s is not None else None
                progress(
                    "  [LIMITER] fix217 ceilings="
                    "[0.891,0.841] "
                    f"pre_limiter_proxy={_proxy} "
                    f"final_true_peak_dbtp={_final_tp217} "
                    f"game_boost_db="
                    f"{_bal.get('game_boost_db') if game_has_audio else None}")
            except Exception as _lim_exc:
                progress(
                    "  [LIMITER] fix217 proxy unavailable: "
                    f"{type(_lim_exc).__name__}: {_lim_exc}")
        # fix236: finished-mix QA (crackle / double /
        # boundary step; drift vs the game track when
        # present).  Measurement only: named warnings are
        # recorded degraded and ear check stays required
        # either way -- numbers never declare it clean.
        try:
            from .audio_qa236 import (
                analyze_file as _qa_final236)
            _bounds_final236 = [
                _e236.get("offset_s")
                for _e236 in (_ga.get("leveling") or [])
                if isinstance(_e236, dict)
                and _safe_float(_e236.get("offset_s"))
                is not None][1:]
            _rep236 = _qa_final236(
                out_path, boundaries_s=_bounds_final236,
                # no reference: BGM dominates the final
                # envelope, so drift vs the game stem
                # would be a spurious lag; drift stays
                # unmeasured here (CLI --reference does
                # stem-vs-stem), ear check decides.
                ffmpeg=FFMPEG,
                true_peak_dbtp=_final_tp217)
            progress(
                "  [AUDIO-QA236] final "
                f"status={_rep236.get('status')} "
                f"clip_pct={_rep236.get('clip_pct')} "
                f"pinned_pct="
                f"{_rep236.get('ceiling_pinned_window_pct')} "
                f"large_delta_per_s="
                f"{_rep236.get('large_delta_per_s')} "
                f"double_proxy={_rep236.get('double_proxy')} "
                f"drift={_rep236.get('drift')} "
                f"boundaries={_rep236.get('boundaries')} "
                "ear_check_required=true")
            for _w236 in _rep236.get("warnings") or []:
                _degraded222(
                    f"audio_qa236_{_w236.get('name')}",
                    f"value={_w236.get('value')} "
                    f"threshold={_w236.get('threshold')} "
                    f"{_w236.get('detail')}", progress)
        except Exception as _qa_exc236:
            _degraded222(
                "audio_qa236_unmeasured",
                f"{type(_qa_exc236).__name__}: "
                f"{_qa_exc236}", progress)
        return str(out_path)
    except Exception as exc:
        if "空でした" in str(exc):
            _degraded222(
                "mix_empty_video_only", exc, progress)
            return _copy_video_only()
        # 出力先がプレイヤー等でロックされている場合は別名で保存
        for i in range(1, 10):
            alt = out_path.with_name(
                f"{out_path.stem}_{i}{out_path.suffix or '.mp4'}")
            try:
                _attempt(alt)
                progress(
                    f"  [WARN] {out_path} に書けなかったため "
                    f"{alt} に保存しました ({exc})")
                return str(alt)
            except Exception as _alt_exc:
                _except_log(
                    f"mix_alt_output_{i}_failed", _alt_exc,
                    progress)
                # fix157: montage_35 left _1.._9 0-byte files
                # when the mix itself (not a file lock) failed
                # on every alt name. Remove failed alts.
                try:
                    if alt.exists() and alt.stat().st_size == 0:
                        alt.unlink()
                except OSError:
                    pass
                continue
        # BGMミックス自体が失敗しても映像だけは残す
        _degraded222("mix_failed_video_only", exc, progress)
        try:
            return _copy_video_only()
        except OSError as copy_exc:
            raise RuntimeError(
                f"出力先 {out_path} に保存できません: "
                f"{copy_exc}") from None


_NVENC_LISTED = None
_GPU_STATE = None
_GPU_LOCK = threading.RLock()  # fix125: parallel workers
# (RLock: bench choice probes GPU state while holding it)


def _gpu_route(nvenc, bench_encode="gpu", bench_scale="gpu",
               lut="gpu", force_cpu=False,
               circuit_tripped=False):
    """fix236 pure: GPU is the default render route.

    Returns {"path", "reason", "degraded"}.  cpu-safe is
    taken only when the probe failed or the GPU path
    actually failed (access-violation circuit / explicit
    force after a failure); both are degraded.  A bench
    that measured CPU faster for one block (fix122/129)
    is a named measured choice, not a degradation, and
    never silently becomes the whole-route default."""
    if force_cpu or circuit_tripped:
        return {"path": "cpu-safe",
                "reason": ("gpu_circuit_tripped"
                           if circuit_tripped
                           else "force_cpu_after_gpu_failure"),
                "degraded": True}
    if not nvenc:
        return {"path": "cpu-safe",
                "reason": "nvenc_probe_failed",
                "degraded": True}
    _cpu_blocks = [name for name, choice in (
        ("encode", bench_encode), ("scale", bench_scale),
        ("lut", lut)) if choice == "cpu"]
    if _cpu_blocks:
        return {"path": "gpu",
                "reason": "bench_measured_cpu_faster:"
                          + ",".join(_cpu_blocks),
                "degraded": False}
    return {"path": "gpu", "reason": "gpu_default",
            "degraded": False}


def _gpu_state(progress=None):
    """fix116 (Aimin: this app uses GPU for everything).

    Probe once with a real 64x64 NVENC encode (listed != usable:
    driver/session limits only show on encode).  CPU encode is
    fallback only when GPU is unavailable, with the reason
    logged.  Decode uses NVDEC (-hwaccel cuda) when the probe
    passed; CPU filters that have no CUDA equivalent (zoompan,
    lut3d, xfade, tmix, eq) stay CPU and are reported as such.
    """
    global _GPU_STATE
    if _GPU_STATE is not None:
        return _GPU_STATE
    with _GPU_LOCK:
        if _GPU_STATE is not None:
            return _GPU_STATE
        return _gpu_state_probe(progress)


def _gpu_state_probe(progress=None):
    global _GPU_STATE
    state = {"nvenc": False, "reason": "not probed"}
    if not _nvenc_encoder_listed():
        state["reason"] = "h264_nvenc not in ffmpeg encoders"
    else:
        try:
            proc = subprocess.run(
                [FFMPEG, "-hide_banner", "-nostats", "-y",
                 "-f", "lavfi", "-i",
                 "color=c=black:s=256x256:d=0.1:r=30",
                 "-c:v", "h264_nvenc", "-cq", "18",
                 "-preset", "p5", "-f", "null", "-"],
                capture_output=True, text=True, timeout=60)
            if proc.returncode == 0:
                state = {"nvenc": True, "reason": "probe encode ok"}
            else:
                state["reason"] = (
                    "nvenc probe failed: "
                    + (proc.stderr or "")[-200:])
        except Exception as exc:
            state["reason"] = f"nvenc probe error: {exc}"
    _GPU_STATE = state
    if progress:
        progress(f"  [GPU] nvenc={state['nvenc']} "
                 f"({state['reason']})")
    if not state["nvenc"]:
        # fix236: GPU is the default route; falling to
        # cpu-safe on probe failure is a named degraded
        # state, never a silent CPU render.
        _degraded222(
            "gpu_probe_failed_cpu_safe",
            f"nvenc unavailable ({state['reason']}); "
            "rendering cpu-safe (libx264, CPU scale/lut)",
            progress)
    return state


_BENCH_STATE = None


def _bench_cache_path():
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "montage_studio" / "gpu_bench.json"


def _bench_block_choice(progress=None):
    """fix122: measured CPU/GPU choice per block (encode, scale).

    Aimin 2026-12-20: auto-pick whichever is faster for this PC.
    Tiny 1s 720p benches, result cached on disk for 30 days so
    normal runs never re-bench.  MONTAGE_GPU_BENCH=0 disables
    (GPU preferred when available, the fix116 behaviour).
    Returns {"encode": "gpu"|"cpu", "scale": "gpu"|"cpu",
             "encode_s": {...}, "scale_s": {...}, "source": str}.
    """
    global _BENCH_STATE
    if _BENCH_STATE is not None:
        return _BENCH_STATE
    with _GPU_LOCK:
        if _BENCH_STATE is not None:
            return _BENCH_STATE
        return _bench_block_choice_locked(progress)


def _bench_block_choice_locked(progress=None):
    global _BENCH_STATE
    default = {"encode": "gpu", "scale": "gpu",
               "encode_s": {}, "scale_s": {}, "source": "default"}
    if not _gpu_state()["nvenc"]:
        default.update(encode="cpu", scale="cpu",
                       source="no-nvenc")
        _BENCH_STATE = default
        return default
    if os.environ.get("MONTAGE_GPU_BENCH", "1") == "0":
        _BENCH_STATE = default
        return default
    cache = _bench_cache_path()
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if (isinstance(data, dict)
                and data.get("bench_version") == 2
                and data.get("ffmpeg") == FFMPEG
                and time.time() - float(data.get("ts") or 0)
                < 30 * 86400
                and data.get("encode") in ("gpu", "cpu")
                and data.get("scale") in ("gpu", "cpu")):
            data["source"] = "cache"
            _BENCH_STATE = data
            if progress:
                progress(f"  [GPU-BENCH] cached encode="
                         f"{data['encode']} scale={data['scale']} "
                         f"encode_s={data.get('encode_s')} "
                         f"scale_s={data.get('scale_s')}")
            return data
    except Exception:
        pass

    def _timeit(cmd):
        t0 = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True,
                              timeout=120)
        if proc.returncode != 0:
            return None
        return round(time.monotonic() - t0, 3)

    src = ["-f", "lavfi", "-i",
           "testsrc2=s=1280x720:r=60:d=1"]
    enc_gpu = _timeit([FFMPEG, "-hide_banner", "-nostats", "-y",
                       *src, "-c:v", "h264_nvenc", "-rc", "vbr",
                       "-cq", "12", "-b:v", "0", "-preset", "p4",
                       "-f", "null", "-"])
    enc_cpu = _timeit([FFMPEG, "-hide_banner", "-nostats", "-y",
                       *src, "-c:v", "libx264", "-crf", "12",
                       "-preset", "fast", "-f", "null", "-"])
    # fix125: lavfi frames are CPU frames; scale_cuda on
    # them always failed, so scale_gpu was None and "cpu"
    # won by default (montage_18/19 scale=cpu).  Upload
    # first: this measures upload+scale+download, the real
    # round trip when the source is not NVDEC-resident.
    scale_gpu = _timeit(
        [FFMPEG, "-hide_banner", "-nostats", "-y",
         *src, "-vf", "format=nv12,hwupload_cuda,"
         "scale_cuda=1920:1080,hwdownload,format=nv12",
         "-f", "null", "-"])
    scale_cpu = _timeit(
        [FFMPEG, "-hide_banner", "-nostats", "-y", *src,
         "-vf", "scale=1920:1080:flags=lanczos",
         "-f", "null", "-"])

    def _pick(gpu_s, cpu_s):
        if gpu_s is None:
            return "cpu"
        if cpu_s is None:
            return "gpu"
        return "gpu" if gpu_s <= cpu_s else "cpu"

    state = {"encode": _pick(enc_gpu, enc_cpu),
             "scale": _pick(scale_gpu, scale_cpu),
             "encode_s": {"gpu": enc_gpu, "cpu": enc_cpu},
             "scale_s": {"gpu": scale_gpu, "cpu": scale_cpu},
             "ffmpeg": FFMPEG, "ts": time.time(),
             "bench_version": 2, "source": "measured"}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    _BENCH_STATE = state
    if progress:
        progress(f"  [GPU-BENCH] measured encode={state['encode']} "
                 f"scale={state['scale']} "
                 f"encode_s={state['encode_s']} "
                 f"scale_s={state['scale_s']} (cached 30d)")
    return state



def _vulkan_device_args():
    """fix129: Vulkan device for libplacebo (LUT) filters."""
    return ["-init_hw_device", "vulkan=vk",
            "-filter_hw_device", "vk"]


def _lut_filter_segment(lut, use_gpu):
    """fix129: per-shot LUT segment, CPU lut3d or GPU libplacebo.

    Measured 2026-12-20 on GTX 1070 Ti (1080p60, warm.cube,
    360 frames, NVDEC in / null out): CPU lut3d median 3.979s,
    libplacebo lut_type=normalized median 2.178s (-45% incl.
    hwupload/hwdownload), SSIM 0.9946 / PSNR 47.5 vs CPU.
    lut_type=native/auto gave SSIM 0.9838 (look change) and
    conversion 0.6537, so normalized is the only GPU mode used.
    xfade_vulkan was measured slower than CPU xfade (+33-35%)
    and covers only 10/15 AI transitions, so xfade stays CPU.
    """
    esc = _escape_filter_path(lut)
    if use_gpu:
        return ("format=yuv420p,hwupload,"
                f"libplacebo=lut={esc}:lut_type=normalized"
                ":format=yuv420p,hwdownload,format=yuv420p")
    # fix110 LUT order: bt709 -> gbrp -> lut3d -> yuv420p.
    return ("scale=in_color_matrix=bt709:out_color_matrix=bt709,"
            "format=gbrp,"
            f"lut3d=file={esc}:interp=tetrahedral,format=yuv420p")


_LUT_BENCH_STATE = None


def _lut_bench_cache_path():
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "montage_studio" / "gpu_bench_lut.json"


def _lut_bench_choice(progress=None):
    """fix129: measured CPU lut3d vs GPU libplacebo choice.

    Separate cache from the encode/scale bench (bench_version 2
    contract untouched).  GPU is picked only when measured at
    least 10% faster including transfers; any probe/bench
    failure keeps the CPU path.  MONTAGE_GPU_BENCH=0 or
    MONTAGE_GPU_LUT=0 forces CPU (unmeasured GPU LUT is never
    used).  Returns {"lut": "gpu"|"cpu", "lut_s": {...},
    "source": str}.
    """
    global _LUT_BENCH_STATE
    if _LUT_BENCH_STATE is not None:
        return _LUT_BENCH_STATE
    with _GPU_LOCK:
        if _LUT_BENCH_STATE is not None:
            return _LUT_BENCH_STATE
        return _lut_bench_choice_locked(progress)


def _lut_bench_choice_locked(progress=None):
    global _LUT_BENCH_STATE
    state = {"lut": "cpu", "lut_s": {}, "source": "default"}
    if (not _gpu_state()["nvenc"]
            or os.environ.get("MONTAGE_GPU_BENCH", "1") == "0"
            or os.environ.get("MONTAGE_GPU_LUT", "1") == "0"):
        state["source"] = "disabled-or-no-nvenc"
        _LUT_BENCH_STATE = state
        return state
    cache = _lut_bench_cache_path()
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if (isinstance(data, dict)
                and data.get("lut_bench_version") == 2
                and data.get("ffmpeg") == FFMPEG
                and time.time() - float(data.get("ts") or 0)
                < 30 * 86400
                and data.get("lut") in ("gpu", "cpu")):
            data["source"] = "cache"
            _LUT_BENCH_STATE = data
            if progress:
                progress(f"  [GPU-BENCH] cached lut={data['lut']} "
                         f"lut_s={data.get('lut_s')}")
            return data
    except Exception:
        pass

    def _timeit(cmd):
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True,
                                  timeout=120)
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return round(time.monotonic() - t0, 3)

    # Identity 17^3 cube: same size/interp cost as the app LUTs.
    cube = None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cube = cache.parent / "bench_identity.cube"
        n = 17
        lines = ['TITLE "bench identity"', f"LUT_3D_SIZE {n}"]
        for b in range(n):
            for g in range(n):
                for r in range(n):
                    lines.append(
                        f"{r/(n-1):.6f} {g/(n-1):.6f} "
                        f"{b/(n-1):.6f}")
        cube.write_text("\n".join(lines) + "\n",
                        encoding="utf-8")
    except OSError:
        cube = None
    if cube is None:
        state["source"] = "bench-cube-failed"
        _LUT_BENCH_STATE = state
        return state
    # 4s at 1080p60: per-shot clip scale.  A 1s bench is
    # Vulkan-init dominated and wrongly picks CPU (measured
    # 1s: cpu 0.58s vs gpu 0.78s; 4s: cpu 2.14s vs gpu 1.41s).
    src = ["-f", "lavfi", "-i",
           "testsrc2=s=1920x1080:r=60:d=4"]
    cpu_s = _timeit([FFMPEG, "-hide_banner", "-nostats", "-y",
                     *src, "-vf",
                     _lut_filter_segment(str(cube), False),
                     "-an", "-f", "null", "-"])
    gpu_s = _timeit([FFMPEG, "-hide_banner", "-nostats", "-y",
                     *_vulkan_device_args(), *src, "-vf",
                     _lut_filter_segment(str(cube), True),
                     "-an", "-f", "null", "-"])
    pick = "gpu" if (cpu_s is not None and gpu_s is not None
                     and gpu_s <= cpu_s * 0.9) else "cpu"
    state = {"lut": pick,
             "lut_s": {"gpu": gpu_s, "cpu": cpu_s},
             "ffmpeg": FFMPEG, "ts": time.time(),
             "lut_bench_version": 2, "source": "measured"}
    try:
        cache.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    _LUT_BENCH_STATE = state
    if progress:
        progress(f"  [GPU-BENCH] measured lut={state['lut']} "
                 f"lut_s={state['lut_s']} (cached 30d)")
    return state


def _enc_args(final=False, cfg=None):
    """Encoder args: NVENC (GPU) adopted fix116, libx264 only
    as logged fallback.  Final CQ16/p5/tune hq keeps quality at
    or above the old crf14/medium; intermediate CQ12/p4.
    fix122: intermediate encode follows the measured bench
    winner; final stays NVENC for quality when available."""
    if cfg and cfg.get("_force_cpu_render"):
        return ["-c:v", "libx264", "-crf", "12",
                "-preset", "fast"]
    if _gpu_state()["nvenc"]:
        if final:
            return ["-c:v", "h264_nvenc", "-rc", "vbr",
                    "-cq", "16", "-b:v", "0",
                    "-maxrate", "40M", "-bufsize", "80M",
                    "-preset", "p5", "-tune", "hq"]  # fix144
        if _bench_block_choice()["encode"] == "cpu":
            return ["-c:v", "libx264", "-crf", "12",
                    "-preset", "fast"]
        return ["-c:v", "h264_nvenc", "-rc", "vbr",
                "-cq", "16", "-b:v", "0",
                "-maxrate", "40M", "-bufsize", "80M",
                "-preset", "p4",
                "-tune", "hq"]  # fix144: p2 halved bitrate (22.4 vs 39.8Mbps montage_30)
    if final and cfg:
        return ["-c:v", "libx264", "-crf", str(cfg["crf"]),
                "-preset", cfg["preset"]]
    return ["-c:v", "libx264", "-crf", "12", "-preset", "fast"]


def _hwaccel_args(cuda_output=False):
    """NVDEC decode args (GPU) or [] for CPU decode fallback.
    cuda_output keeps frames on GPU for scale_cuda (fix125);
    the caller must hwdownload before CPU filters."""
    if _gpu_state()["nvenc"]:
        args = ["-hwaccel", "cuda"]
        if cuda_output:
            args += ["-hwaccel_output_format", "cuda"]
        return args
    return []



_SHARED_DECODE_CACHE = {}


def _shared_decode(path, w=160, h=90):
    """fix141 critic/glitch decode integration: one decode
    yields gray frames (glitch) + black segments (critic
    pre-gate).  Cached by path+size+mtime; fallback to the
    legacy separate passes on any failure."""
    _key = None
    try:
        _st = Path(str(path)).stat()
        _key = (str(Path(str(path)).resolve()), _st.st_size,
                _st.st_mtime_ns, w, h)
        if _key in _SHARED_DECODE_CACHE:
            return _SHARED_DECODE_CACHE[_key]
    except OSError:
        pass
    frames, segs = [], []
    if os.environ.get("MONTAGE_SHARED_DECODE") != "0":
        for _hw in ((["-hwaccel", "cuda"], [])
                    if _gpu_state().get("nvenc") else ([],)):
            try:
                proc = subprocess.run(
                    [FFMPEG, "-hide_banner", "-nostats", *_hw,
                     "-i", str(path), "-filter_complex",
                     f"[0:v]split=2[g141][b141];"
                     f"[g141]scale={w}:{h},format=gray[gray];"
                     "[b141]scale=320:-2,"
                     "blackdetect=d=0.5:pix_th=0.10[blk]",
                     "-map", "[gray]", "-f", "rawvideo", "-",
                     "-map", "[blk]", "-an", "-f", "null", "-"],
                    capture_output=True, timeout=600)
            except Exception:
                proc = None
            if proc is not None and proc.returncode == 0 \
                    and proc.stdout:
                raw = proc.stdout
                size = w * h
                frames = [raw[i:i + size] for i in range(
                    0, len(raw) - size + 1, size)]
                segs = [(float(m.group(1)), float(m.group(2)))
                        for m in re.finditer(
                            r"black_start:([0-9.]+) "
                            r"black_end:([0-9.]+)",
                            (proc.stderr or b"").decode(
                                "utf-8", "replace"))]
                break
    if not frames:
        # legacy fallback (coexistence)
        for _hw in ((["-hwaccel", "cuda"], [])
                    if _gpu_state().get("nvenc") else ([],)):
            proc = subprocess.run(
                [FFMPEG, "-hide_banner", "-nostats", *_hw,
                 "-i", str(path),
                 "-vf", f"scale={w}:{h},format=gray",
                 "-f", "rawvideo", "-"],
                capture_output=True, timeout=600)
            if proc.returncode == 0 and proc.stdout:
                break
        raw = proc.stdout or b""
        size = w * h
        frames = [raw[i:i + size] for i in range(
            0, len(raw) - size + 1, size)]
    result = (frames, segs)
    if _key is not None:
        if len(_SHARED_DECODE_CACHE) > 32:
            _SHARED_DECODE_CACHE.clear()
        _SHARED_DECODE_CACHE[_key] = result
    return result


def _small_gray_frames(path, w=160, h=90):
    """Decode small gray frames for isolated-frame detection."""
    return _shared_decode(path, w, h)[0]


GLITCH_REPAIR_CAP = 100          # fix123 target: <=100 repairs
# fix124: montage_19 had 311 candidates (strong36 +
# promoted139 + weak136); the fix123 cap=100 dropped 75
# promoted frames and left 211 unrepaired, and 38 strong
# isolated frames reached the final video.  Measured repair
# speed is ~0.45s/frame (100 frames in 44.91s), so repairing
# every candidate (311) estimates ~140s, inside the 150s
# target.  The effective cap is therefore 400: strong and
# promoted are always repaired first, remaining budget is
# filled with weak candidates.  GLITCH_REPAIR_CAP keeps its
# fix123 value (existing tests/audit contract, coexistence);
# select_glitch_repair() with no explicit cap uses the
# fix124 effective cap.
GLITCH_REPAIR_CAP_EFFECTIVE = 400
GLITCH_REPAIR_TIME_TARGET_S = 150.0
GLITCH_REPAIR_SECONDS_PER_FRAME = 0.45  # montage_19 measured


def classify_isolated_frames(frames):
    """fix123 span-ratio recalibration (fix122 tiers kept).

    montage_18: strong-only repair (d>30, ratio<0.35) let 39
    strong isolated frames back into the final video; verified
    foreign frames sit at d~=18-34 with span~=1-3, i.e. most
    fall in the weak tier.  Offline sweep: d>=12 and
    span<0.15*dmin separated real/foreign far better than
    raising d (span ratio 0.35 -> 97 hits, 0.15 -> 38 hits,
    matching the 39 reported).  So: legacy strong/weak tiers
    are unchanged (coexistence, fix122 tests/audit), and weak
    candidates whose span ratio is tight (<0.15) are promoted
    into the repair set.  Every candidate carries d / span /
    span_ratio / phase (frame % 3 within this source=shot) so
    the next calibration is numeric; the dominant phase is
    estimated per source from its own candidate mod-3
    distribution, never by absolute frame number (montage_18
    phases were spread 28/21/13 across shots).
    Returns {"strong", "weak", "promoted", "repair",
    "candidates", "phase_counts", "dominant_phase", "hist",
    "diff_mean", "diff_20hz_amp", "diff_20hz_ratio"}.
    fix124: diff_20hz_* measures the 20Hz (period-3-frame at
    60fps, the 0.05s key interval) component of the
    consecutive-frame diff series, so a blend/phase/static
    experiment can be judged on candidate count + phase
    distribution + 20Hz pulsation together, not count alone.
    """
    def diff(a, b):
        return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))
    strong, weak, promoted, candidates = [], [], [], []
    hist = {"12-20": 0, "20-30": 0, "30-50": 0, "50+": 0}
    phase_counts = {"0": 0, "1": 0, "2": 0}
    if len(frames) < 3:
        return {"strong": strong, "weak": weak,
                "promoted": promoted, "repair": [],
                "candidates": candidates,
                "phase_counts": phase_counts,
                "dominant_phase": None, "hist": hist,
                "diff_mean": 0.0, "diff_20hz_amp": 0.0,
                "diff_20hz_ratio": 0.0}
    # Consecutive diffs computed once (fix121 recomputed 3x).
    consec = [diff(frames[i], frames[i + 1])
              for i in range(len(frames) - 1)]
    for i in range(1, len(frames) - 1):
        d1, d2 = consec[i - 1], consec[i]
        if d1 < 12.0 or d2 < 12.0:
            continue
        dmin = min(d1, d2)
        span = diff(frames[i - 1], frames[i + 1])
        span_ratio = span / dmin if dmin > 0 else 1.0
        if span_ratio >= 0.45:
            continue
        if dmin < 20:
            hist["12-20"] += 1
        elif dmin < 30:
            hist["20-30"] += 1
        elif dmin < 50:
            hist["30-50"] += 1
        else:
            hist["50+"] += 1
        phase = i % 3
        phase_counts[str(phase)] += 1
        if dmin > 30.0 and span_ratio < 0.35:
            tier = "strong"
            strong.append(i)
        elif span < 0.15 * dmin:
            # fix123 promotion: weak tier, tight span ratio.
            tier = "promoted"
            weak.append(i)
            promoted.append(i)
        else:
            tier = "weak"
            weak.append(i)
        candidates.append({
            "frame": i, "d": round(dmin, 3),
            "d1": round(d1, 3), "d2": round(d2, 3),
            "span": round(span, 3),
            "span_ratio": round(span_ratio, 4),
            "phase": phase, "tier": tier})
    # Dominant phase per source/shot; a tie means no dominant
    # phase (do not invent one from absolute numbering).
    _top = max(phase_counts.values())
    _winners = [int(k) for k, v in phase_counts.items()
                if v == _top and _top > 0]
    dominant = _winners[0] if len(_winners) == 1 else None
    # fix124 20Hz component of the diff series (Goertzel at
    # 1/3 cycle/sample = 20Hz at 60fps).  Amplitude is
    # normalised per sample; ratio is amplitude / mean diff.
    _diff_mean = (sum(consec) / len(consec)) if consec else 0.0
    _re = _im = 0.0
    for _i, _d in enumerate(consec):
        _ang = -2.0 * math.pi * _i / 3.0
        _re += (_d - _diff_mean) * math.cos(_ang)
        _im += (_d - _diff_mean) * math.sin(_ang)
    _amp = (2.0 * math.hypot(_re, _im) / len(consec)
            if consec else 0.0)
    return {"strong": strong, "weak": weak,
            "promoted": promoted,
            "repair": sorted(strong + promoted),
            "candidates": candidates,
            "phase_counts": phase_counts,
            "dominant_phase": dominant, "hist": hist,
            "diff_mean": round(_diff_mean, 4),
            "diff_20hz_amp": round(_amp, 4),
            "diff_20hz_ratio": round(
                _amp / _diff_mean, 4) if _diff_mean > 0 else 0.0}


def select_glitch_repair(classifications, cap=None):
    """Global repair selection (fix123 tiers, fix124 cap).

    Strong frames are always repaired (fix122 tier survives,
    even if strong alone exceeds the cap).  Promoted frames
    come next, then weak (non-promoted) candidates fill any
    remaining budget (fix124: montage_19's 311 candidates all
    fit the effective cap of 400 at ~0.45s/frame ~= 140s).
    Within a tier, priority is (1) the shot's own dominant
    phase, (2) tighter span_ratio, (3) larger d.  Phase only
    prioritises; it never filters by absolute frame number.
    An explicit cap keeps the fix123 behaviour for callers
    and tests that pass one.  Returns (per-source repair
    lists, dropped candidate count).
    """
    if cap is None:
        cap = GLITCH_REPAIR_CAP_EFFECTIVE
    strong_total = sum(len(c["strong"])
                         for c in classifications)
    budget = max(0, cap - strong_total)
    pool = []
    for si, cls in enumerate(classifications):
        cand = {c["frame"]: c for c in cls["candidates"]}
        promoted = set(cls["promoted"])
        for frame in cls["promoted"]:
            c = cand.get(frame, {})
            pool.append((0,
                0 if (cls.get("dominant_phase") is not None
                      and c.get("phase")
                      == cls["dominant_phase"]) else 1,
                c.get("span_ratio", 1.0), -c.get("d", 0.0),
                si, frame))
        for frame in cls["weak"]:
            if frame in promoted:
                continue  # promoted already pooled above
            c = cand.get(frame, {})
            pool.append((1,
                0 if (cls.get("dominant_phase") is not None
                      and c.get("phase")
                      == cls["dominant_phase"]) else 1,
                c.get("span_ratio", 1.0), -c.get("d", 0.0),
                si, frame))
    pool.sort()
    keep = {(si, frame) for *_k, si, frame in pool[:budget]}
    dropped = len(pool) - len(keep)
    selected = []
    for si, cls in enumerate(classifications):
        selected.append(sorted(
            list(cls["strong"])
            + [f for f in cls["weak"]
               if (si, f) in keep]))
    return selected, dropped


def detect_isolated_frames(frames, tier="strong"):
    """Isolated frames for one tier (default legacy strong,
    fix122; tier="repair" = strong + span-promoted, fix123).
    Frame i differs from both neighbours while neighbours
    resemble each other = foreign-scene frame (Aimin's
    flicker definition)."""
    return classify_isolated_frames(frames)[tier]


def repair_isolated_frames(path, glitches, progress=None):
    """Replace isolated frames with the previous frame (safety
    net only; count is reported so root cause stays visible)."""
    if not glitches:
        return str(path), 0
    src = Path(str(path))
    # fix122: cache key carries the strong count; a repaired
    # file newer than the source is reused as-is.
    # NVENC intermediate is h264, which the webm muxer
    # rejects; filmed material is .webm, so the repaired
    # file becomes .mp4 on the GPU path.
    _suffix = ".mp4" if _gpu_state()["nvenc"] else src.suffix
    # fix125: repair re-encode follows the measured encode
    # winner like every other intermediate (was hard NVENC).
    _repair_gpu = (_gpu_state()["nvenc"]
                   and _bench_block_choice()["encode"] == "gpu")
    _key = hashlib.sha1(
        ",".join(str(g) for g in sorted(glitches))
        .encode()).hexdigest()[:8]
    dst = src.with_name(
        src.stem + f"_glitchfixed_s{len(glitches)}_{_key}"
        + _suffix)
    try:
        if (dst.is_file() and dst.stat().st_size > 0
                and dst.stat().st_mtime >= src.stat().st_mtime):
            if progress:
                progress(f"  [RAW-GLITCH] {src.name} "
                         f"repair cache hit: {dst.name}")
            return str(dst), len(glitches)
    except OSError:
        pass
    # probe size/fps
    probe = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate",
         "-of", "csv=p=0", str(src)],
        capture_output=True, text=True, timeout=60)
    parts = (probe.stdout or "").strip().split(",")
    if len(parts) < 3:
        return str(path), 0
    w, h = int(parts[0]), int(parts[1])
    fps = parts[2] if "/" in parts[2] else "60/1"
    size = w * h * 3
    # fix122: montage_17 repair was a serial CPU libvpx-vp9
    # lossless encode of the whole material (1487s) and it
    # silently dropped the audio track.  Now: NVENC
    # intermediate when GPU is available, else VP9 lossless
    # with realtime/fast options; audio is stream-copied
    # from the source (video-only retry if copy fails).
    if _repair_gpu:
        venc = ["-c:v", "h264_nvenc", "-rc", "vbr", "-cq", "11",
                "-b:v", "0", "-preset", "p3"]
    elif _gpu_state()["nvenc"]:
        venc = ["-c:v", "libx264", "-crf", "11",
                "-preset", "fast"]
    else:
        venc = ["-c:v", "libvpx-vp9", "-lossless", "1",
                "-deadline", "realtime", "-cpu-used", "8",
                "-row-mt", "1", "-threads", "8"]
    bad = set(glitches)

    def _run_repair(audio_mode):  # "copy" | "encode" | "none"
        dec = subprocess.Popen(
            [FFMPEG, "-hide_banner", "-nostats", "-i", str(src),
             "-vf", "format=rgb24", "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE)
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
               "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{w}x{h}", "-r", fps, "-i", "-"]
        if audio_mode != "none":
            cmd += ["-i", str(src), "-map", "0:v",
                    "-map", "1:a?"]
            if audio_mode == "copy":
                cmd += ["-c:a", "copy"]
            elif dst.suffix.lower() == ".webm":
                cmd += ["-c:a", "libopus", "-b:a", "160k"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
        cmd += venc + ["-pix_fmt", "yuv420p", str(dst)]
        enc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        prev = None
        idx = 0
        repaired = 0
        try:
            while True:
                frame = dec.stdout.read(size)
                if len(frame) < size:
                    break
                if idx in bad and prev is not None:
                    enc.stdin.write(prev)
                    repaired += 1
                else:
                    enc.stdin.write(frame)
                    prev = frame
                idx += 1
        finally:
            dec.stdout.close()
            try:
                enc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            dec.wait(timeout=120)
            enc.wait(timeout=600)
        return repaired, enc.returncode

    repaired, rc = _run_repair("copy")
    if rc != 0 or not (dst.exists() and dst.stat().st_size > 0):
        if progress:
            progress(f"  [RAW-GLITCH] {src.name} audio-copy "
                     f"repair failed (rc={rc}), retrying "
                     "with audio re-encode")
        repaired, rc = _run_repair("encode")
    if rc != 0 or not (dst.exists() and dst.stat().st_size > 0):
        if progress:
            progress(f"  [RAW-GLITCH] {src.name} audio "
                     f"repair failed (rc={rc}), retrying "
                     "video-only")
        repaired, rc = _run_repair("none")
    if repaired and rc == 0 and dst.exists() \
            and dst.stat().st_size > 0:
        return str(dst), repaired
    return str(path), 0


def measure_flicker(path):
    """fix116 flicker measurement: per-frame luma (signalstats
    YAVG) jumps + consecutive-frame SSIM at 320x180.

    montage_13 flicker candidates were nearClip pop-in, beat/
    skillshot pulse and tmix; this gives the numbers to split
    them (target luma_jump_p95 <= 0.05 of full scale)."""
    import re as _re
    out = {"luma_jump_p95": None, "luma_jump_max": None,
           "ssim_min": None, "ssim_p05": None,
           "jump_frames": [], "frames": 0}
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
             "-vf", "scale=320:180,signalstats,"
                    "metadata=print:key=lavfi.signalstats.YAVG",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=600)
        lumas = [float(v) for v in _re.findall(
            r"YAVG=([0-9.]+)", proc.stderr or "")]
        if len(lumas) >= 2:
            jumps = [abs(b - a) / 255.0
                     for a, b in zip(lumas, lumas[1:])]
            js = sorted(jumps)
            out["frames"] = len(lumas)
            out["luma_jump_p95"] = round(
                js[min(len(js) - 1, int(0.95 * len(js)))], 4)
            out["luma_jump_max"] = round(max(jumps), 4)
            out["jump_frames"] = [
                i + 1 for i, j in enumerate(jumps)
                if j > 0.08][:50]
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
             "-filter_complex",
             "[0:v]scale=320:180,split[a][b];"
             "[b]trim=start_frame=1,setpts=PTS-STARTPTS[b1];"
             "[a]setpts=PTS-STARTPTS[a1];"
             "[a1][b1]ssim=stats_file=-",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=600)
        ssims = [float(v) for v in _re.findall(
            r"All:([0-9.]+)", proc.stderr or "")]
        if ssims and ssims[-1] >= 0.999999:
            ssims = ssims[:-1]  # spurious final self-compare
        if ssims:
            ss = sorted(ssims)
            out["ssim_min"] = round(ss[0], 4)
            out["ssim_p05"] = round(
                ss[min(len(ss) - 1, int(0.05 * len(ss)))], 4)
    except Exception as exc:
        out["error"] = str(exc)
    return out


def _nvenc_encoder_listed():
    """fix113: probe only.  Final encode stays libx264 until
    Aimin compares NVENC quality side by side; this just logs
    whether the encoder exists in this ffmpeg build."""
    global _NVENC_LISTED
    if _NVENC_LISTED is None:
        try:
            proc = subprocess.run(
                [FFMPEG, "-hide_banner", "-encoders"],
                capture_output=True, text=True, timeout=30)
            _NVENC_LISTED = "h264_nvenc" in (proc.stdout or "")
        except Exception:
            _NVENC_LISTED = False
    return _NVENC_LISTED


# fix236: shot fields that never change the rendered shot
# pixels/audio.  game_audio is a diagnostic record (pid,
# rms, anchor counts); the audio itself lives in the
# render_source file, whose identity is fingerprinted
# separately.  _kill_context_cache is filming input already
# baked into the filmed clip.  render_source is excluded
# here so a replaced/repaired source is named
# source_changed, not masked as shot_changed.
_SHOT_NONPIXEL_KEYS = frozenset((
    "reason", "evaluation", "evaluations", "_derived",
    "ai_reason", "skip_render", "skip_reason",
    "game_audio", "_kill_context_cache", "render_source",
    "ai_capture_pass_planned", "ai_capture_pass_executed",
    "ai_capture_pass_winner", "qa", "detect_s", "judge_s"))


def _hashable_shot(value):
    # fix140: strip non-pixel metadata so round2 re-renders
    # only shots whose techniques/params actually changed.
    if isinstance(value, dict):
        return {k: _hashable_shot(v) for k, v in value.items()
                if not k.startswith("critic_")
                and k not in _SHOT_NONPIXEL_KEYS}
    if isinstance(value, (list, tuple)):
        return [_hashable_shot(v) for v in value]
    return value


def _source_identity(path):
    """fix231: material identity = path|size|mtime_ns.

    A replaced source file at the same path must never
    reuse stale prerender pixels."""
    if not path:
        return None
    try:
        st = Path(str(path)).stat()
        return (f"{Path(str(path)).resolve()}|{st.st_size}"
                f"|{st.st_mtime_ns}")
    except OSError:
        return f"{path}|missing"


# fix236: cfg keys that cannot change a rendered shot.
# fix231 hashed every scalar, so keys mutated between the
# prerender (filming time) and render_final_mp4, or during
# round 1 for the final grade/mix (ai_beat_pulse,
# bgm/game volume), made cfg_changed fire for every shot
# (montage_58 render cache hit 0/11).  Denylist, not
# whitelist: an unknown future key still invalidates.
# ai_base_lut/saturation/contrast DO change shot pixels
# and stay in (prerender cfg now carries them too, see
# _apply_base_grade_cfg).
_CFG_NONPIXEL_KEYS = frozenset((
    "game_audio_diag", "target_duration_seconds",
    "climax_position", "pre_kill_seconds",
    "post_kill_seconds", "beat_snap_tolerance",
    "game_volume", "bgm_volume", "ai_beat_pulse",
    "ai_sfx_ducking", "fade_in_seconds",
    "fade_out_seconds", "ai_director", "ai_required",
    "replayonly_mode", "critic_enabled",
    "critic_max_rounds", "critic_abort_on_timeout",
    "vlm_model", "vlm_url", "vlm_timeout",
    "use_janetto_refs", "ref_frames_per_shot",
    "target_player", "protagonist_champion",
    "recording_dir", "replay_film", "replay_id",
    "parallel_workers", "effect_peak_enabled",
    "allow_non_ai_test", "capture_pass_max_extra",
    "ffmpeg", "ollama_url", "ai_skill_audio_events"))


def _cfg_fingerprint(cfg):
    """fix231/236: hash of cfg values that can change a
    rendered shot (non-pixel/volatile keys excluded)."""
    if not isinstance(cfg, dict):
        return None
    keep = {}
    for k, v in cfg.items():
        if k in _CFG_NONPIXEL_KEYS or str(k).startswith(
                ("_prerender", "_generation")):
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            keep[k] = v
        elif isinstance(v, (list, tuple)) and all(
                isinstance(x, (str, int, float, bool))
                for x in v):
            keep[k] = list(v)
        elif isinstance(v, dict) and all(
                isinstance(x, (str, int, float, bool))
                for x in v.values()):
            # fix236: luts / skillshot_colors maps were
            # silently dropped by fix231; they do change
            # pixels, so a remap must invalidate.
            keep[k] = dict(sorted(v.items()))
    try:
        payload = json.dumps(keep, sort_keys=True,
                             default=str)
    except Exception as _exc:
        _except_log("cfg_fingerprint", _exc, once=True)
        return None
    return hashlib.sha256(
        payload.encode("utf-8")).hexdigest()


def _shot_render_fingerprint(shot, cfg):
    """fix231: prerender/render reuse fingerprint =
    whole shot + full cfg + source material identity.
    Components stay separate so a mismatch can be named."""
    try:
        shot_payload = json.dumps(
            _hashable_shot(shot), sort_keys=True,
            default=str)
        shot_hash = hashlib.sha256(
            shot_payload.encode("utf-8")).hexdigest()
    except Exception as _exc:
        _except_log("shot_render_hash", _exc, once=True)
        return None
    return {"shot": shot_hash,
            "cfg": _cfg_fingerprint(cfg),
            "source": _source_identity(
                (shot or {}).get("render_source")),
            "zoom_mode": _zoom_mode(cfg)}


def _prerender_reuse_decision(stored, shot, cfg):
    """fix231 pure: (reuse, reason) for a prerender entry.

    Reason names the first mismatched component instead
    of silently re-rendering."""
    if not isinstance(stored, dict):
        return False, "no_fingerprint"
    current = _shot_render_fingerprint(shot, cfg)
    if current is None:
        return False, "fingerprint_unavailable"
    for part in ("shot", "cfg", "source", "zoom_mode"):
        if stored.get(part) != current.get(part):
            return False, f"{part}_changed"
    return True, "match"


def _shot_render_hash(shot, cfg):
    """fix113/231: identity of everything that changes a
    shot's rendered pixels.  Any doubt -> different hash
    -> re-render."""
    fp = _shot_render_fingerprint(shot, cfg)
    if fp is None:
        return None
    return hashlib.sha256(json.dumps(
        fp, sort_keys=True, default=str).encode(
            "utf-8")).hexdigest()


def _render_cache_key(index, shot, cfg):
    """fix153: shot-render cache key.  Hash covers shot
    presentation + cfg; render_source is explicit so a
    replaced source file never reuses stale pixels."""
    _h = _shot_render_hash(shot, cfg)
    if not _h:
        return None
    return (int(index), _h,
            str((shot or {}).get("render_source")))


def _render_cache_lookup(cache, index, shot, cfg):
    """fix153: (path, dur) for an identical earlier
    render in ANY round, else None.  Reverting a shot
    to round-1 techniques reuses the round-1 file
    (montage_33 round 3 re-rendered shot-005 for 105s
    because only the previous round was retained)."""
    if not isinstance(cache, dict):
        return None
    key = _render_cache_key(index, shot, cfg)
    if key is None:
        return None
    hit = cache.get(key)
    if hit and Path(str(hit[0])).exists():
        return (hit[0], hit[1])
    return None


def _render_cache_store(cache, index, shot, cfg, path, dur):
    if not isinstance(cache, dict) or not path:
        return
    key = _render_cache_key(index, shot, cfg)
    if key is not None:
        cache[key] = (path, dur)



def _glitch_cache_path(out_mp4):
    return Path(str(out_mp4)).parent / \
        ".montage_glitch_cache.json"


def _glitch_cache_key(src):
    try:
        st = Path(str(src)).stat()
        return (f"{Path(str(src)).resolve()}|{st.st_size}|"
                f"{st.st_mtime_ns}")
    except OSError:
        return None


def _glitch_cache_load(out_mp4):
    try:
        data = json.loads(_glitch_cache_path(out_mp4)
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _glitch_cache_store(out_mp4, cache):
    try:
        # keep the cache bounded; newest entries last
        items = list(cache.items())[-64:]
        _glitch_cache_path(out_mp4).write_text(
            json.dumps(dict(items), ensure_ascii=False),
            encoding="utf-8")
    except Exception:
        pass


def _apply_base_grade_cfg(cfg, shot_plan):
    """fix236: (cfg, applied) with the AI fixed base grade
    (ai_base_lut/saturation/contrast) wired in.

    render_final_mp4 always applied this; the filming
    prerender did not, so every prerender was rendered
    without the base grade and its fingerprint could never
    match (cfg_changed, montage_58 hit 0/11).  Both paths
    now share this one wiring."""
    _bg = ((shot_plan or {}).get("ai_master") or {}).get(
        "base_grade") or {}
    if not (isinstance(_bg, dict) and (
            _bg.get("lut") or _bg.get("saturation") is not None
            or _bg.get("contrast") is not None)):
        return cfg, False
    out = dict(cfg or {})
    if _bg.get("lut"):
        out["ai_base_lut"] = _bg["lut"]
    # fix238: fixed base within the effective range on
    # BOTH paths (prerender + final share this wiring), so
    # the base cannot sink grey-dark early or blow out
    # late (montage_59).  Non-numeric = dropped, never a
    # program default; effect-only enhancement stays in
    # the masked wash (fix215/222), base itself unmoved.
    if _safe_float(_bg.get("saturation")) is not None:
        out["ai_base_saturation"] = _clamp(
            _bg["saturation"], 0.90, 1.25, 1.0)
    if _safe_float(_bg.get("contrast")) is not None:
        out["ai_base_contrast"] = _clamp(
            _bg["contrast"], CONTRAST_RANGE[0],
            CONTRAST_RANGE[1], 1.0)
    return out, True


def render_final_mp4(shot_plan, source_video, audio_file,
                     out_mp4, cfg, progress=print):
    cfg = _sanitize_cfg(cfg)
    progress = _wrap_progress(progress)
    if not isinstance(shot_plan, dict):
        shot_plan = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    shots = [sh if isinstance(sh, dict) else {} for sh in shots]
    if len(shots) > 200:
        progress(f"  [WARN] ショット数が多すぎるため "
                 f"{len(shots)} -> 200 に制限します")
        shots = shots[:200]
    music = shot_plan.get("music")
    if not isinstance(music, dict):
        music = {}
    if not out_mp4:
        out_mp4 = str(Path.cwd() / "montage.mp4")
    out_mp4 = str(out_mp4)
    try:
        Path(out_mp4).parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    fps = cfg["fps"]
    # fix145: game-audio diag from filming (PID process
    # loopback / dor_sync / bgm_only) rides in cfg for the mix.
    if isinstance(shot_plan.get("game_audio"), dict):
        cfg = dict(cfg)
        cfg["game_audio_diag"] = shot_plan["game_audio"]
    # fix145 [COLOR_AUDIT]: per-shot lut/dominant/fx/chroma so
    # colour bugs are diagnosable from the log alone.
    for _sh in shots:
        _tech = [t for t in (_sh.get("ai_techniques") or [])
                 if isinstance(t, str)]
        _chroma = 8 if "fx_chromatic_burst" in _tech else (
            6 if any(t in _tech for t in (
                "fx_chromatic_aberration",
                "chromatic_aberration", "fx_rgb_split"))
            else 0)
        progress(
            f"  [COLOR_AUDIT] {_sh.get('shot_id')}: "
            f"lut={_sh.get('ai_lut')} "
            f"dominant={_sh.get('ai_dominant_color')} "
            f"fx={[t for t in _tech if t.startswith('fx_')]} "
            f"chroma_shift_px={_chroma}")
    # fix153 [COLOR_BASE] soft scatter log (janetto
    # method: one base grade + climax accent; cinema
    # bars kept).  Log only, never a stop/rewrite.
    try:
        from .ai_director import color_base_metrics as _cbm
        _am = shot_plan.get("ai_master") or {}
        progress(
            "  [COLOR_BASE] "
            f"{_cbm(shots, _am.get('base_grade'), _am.get('dominant_color_plan'))} "
            "soft_only=true cinema_bars=kept")
    except Exception as _cb_exc:
        progress(f"  [COLOR_BASE] skipped ({_cb_exc})")
    # fix215/236: wire AI fixed base grade into cfg for
    # all shots (same helper the filming prerender uses,
    # so prerender pixels and fingerprint match).
    cfg, _bg_applied = _apply_base_grade_cfg(cfg, shot_plan)
    if _bg_applied:
        progress(f"  [COLOR_BASE] fixed base lut="
                 f"{cfg.get('ai_base_lut')} sat="
                 f"{cfg.get('ai_base_saturation')} con="
                 f"{cfg.get('ai_base_contrast')} "
                 "effect_only=true")
    # fix111: measured beat grid for AI beat_effect execution
    _bs = measure_beat_sync(
        shots, music.get("beats") or [],
        music.get("downbeats") or [])
    progress(f"  [BEAT-SYNC] cut_delta_ms={_bs['cut_beat_delta_ms']}"
             f" kill_downbeat_delta_ms="
             f"{_bs['kill_downbeat_delta_ms']}")
    # fix112 measurement-first logs (fps feel / diversity / fill)
    _bp0 = _beat_params(music.get("beats") or [], 0.5)
    _tmix = [(_tmix_filter(sh.get("ai_motion_blur")) or "none")
             for sh in shots]
    progress(f"  [TEMPORAL] tmix={_tmix} "
             f"shake_freq_hz={_shake_freq_rad(cfg) / 6.2832:.1f} "
             f"pulse_width_ms={_pulse_width_ms(_bp0['period'])} "
             f"beat_period={_bp0['period']}")
    _eff = sorted({str(sh.get("ai_kill_effect")) for sh in shots})
    _col = sorted({str(sh.get("ai_skillshot_color"))
                   for sh in shots})
    _fast = [_safe_float(sh.get("ai_speed_fast")) for sh in shots]
    _fast = [f for f in _fast if f is not None]
    _combos = ["->".join(sh.get("ai_viewpoint_sequence") or [])
               for sh in shots]
    _emph = [_safe_float(sh.get("ai_skillshot_emphasis"))
             for sh in shots]
    _emph = [e for e in _emph if e is not None]
    # fix118 diagnostic: which shots carry pulse/flash so a
    # [FLICKER] jump can be split post-process vs filming.
    progress("  [PULSE] " + " ".join(
        f"{sh.get('shot_id')}:beat={sh.get('ai_beat_effect')}"
        f"/kill={sh.get('ai_kill_effect')}"
        f"/flash={_safe_float(sh.get('ai_flash_brightness'))}"
        for sh in shots))
    progress(f"  [DIVERSITY] kill_effect={_eff} color={_col} "
             f"speed_fast_range="
             f"{(min(_fast), max(_fast)) if _fast else None} "
             f"unique_viewpoint_combos={len(set(_combos))} "
             f"viewpoint_combos={_combos} "
             f"emphasis_range="
             f"{(min(_emph), max(_emph)) if _emph else None}")
    _seg_dur = _safe_float(music.get("duration"))
    _shots_total = sum(
        max(0.0, _safe_float(sh.get("output_end"), 0.0)
            - _safe_float(sh.get("output_start"), 0.0))
        for sh in shots)
    progress(f"  [SEGMENT] shots={len(shots)} "
             f"shots_total={_shots_total:.2f}s "
             f"segment={_seg_dur}s fill="
             f"{(_shots_total / _seg_dur) if _seg_dur else None}")
    _bp = _beat_params(music.get("beats") or [], 0.5)
    if _bp["period"]:
        cfg = dict(cfg)
        cfg["_beat_period"] = _bp["period"]
        cfg["_beat_first"] = _bp["first"]
    # fix236: shot-render cfg snapshot.  Round 1 mutates
    # cfg for the final grade/mix (ai_beat_pulse,
    # bloom_opacity mean, bgm/game volume); shot cache
    # lookup/store and shot workers must keep using the
    # cfg the shots were actually rendered with, or every
    # critic-round lookup misses (cfg_changed).
    _shot_cfg = dict(cfg)
    try:
        _src_exists = bool(source_video) and \
            Path(str(source_video)).exists()
    except (OSError, ValueError):
        _src_exists = False
    if not _src_exists:
        raise FileNotFoundError(
            f"Source video not found: {source_video}")
    if audio_file:
        try:
            _aud_exists = Path(str(audio_file)).is_file()
        except (OSError, ValueError):
            _aud_exists = False
        if not _aud_exists:
            raise FileNotFoundError(
                f"Music file not found: {audio_file}")
    info = _probe_video_info(source_video)
    source_dur = info["duration"] if info else 60.0
    has_audio = bool(info and info.get("audio"))
    # Mixed-source plans (multiangle) give each shot its own render_source.
    # Probe once per unique file and fall back to the primary source.
    _src_info = {str(source_video): info}

    def _shot_source(shot):
        src = shot.get("render_source") if isinstance(shot, dict) else None
        if not isinstance(src, (str, os.PathLike)) or not str(src):
            src = source_video
        src = str(src)
        if src not in _src_info:
            _src_info[src] = _probe_video_info(src)
        inf = _src_info.get(src) or {}
        dur = _safe_float(inf.get("duration"))
        if dur is None or dur <= 0:
            dur = source_dur
        return src, dur, bool(inf.get("audio"))
    progress(f"  source: {source_dur:.1f}s, "
             f"{len(shots)} shots, audio="
             f"{'yes' if has_audio else 'no'}")
    _gs = _gpu_state(progress)
    _bench0 = _bench_block_choice(progress)
    _route236 = _gpu_route(
        _gs["nvenc"], _bench0.get("encode"),
        _bench0.get("scale"),
        _lut_bench_choice(progress).get("lut"),
        circuit_tripped=_gpu_shot_circuit_tripped())
    progress(f"  [GPU-ROUTE] path={_route236['path']} "
             f"reason={_route236['reason']} "
             f"degraded={_route236['degraded']}")
    progress(f"  [ENCODER] gpu_nvenc={_gs['nvenc']} "
             f"({_gs['reason']}), final="
             f"{'h264_nvenc CQ16 p5 maxrate40M' if _gs['nvenc'] else 'libx264 (CPU fallback)'}, "
             "intermediate="
             f"{_bench0['encode']}"
             f"({'h264_nvenc CQ16 p4 maxrate40M' if _bench0['encode'] == 'gpu' else 'libx264 crf12 fast'}), "
             f"shot_scale={_bench0['scale']}, "
             f"lut={_lut_bench_choice(progress)['lut']}, "
             "decode=NVDEC(cuda) if gpu, CPU filters remain: "
             "zoompan/xfade/tmix/eq (xfade_vulkan measured "
             "slower, not adopted)")
    # fix122: RAW-FLICKER is diagnostic only and no longer
    # runs on normal runs (MONTAGE_RAW_FLICKER=1 enables).
    # Glitch detect/repair always runs, separately guarded so
    # a diagnostic failure can never skip the repair.
    _render_timings = {}
    shot_plan["render_timings"] = _render_timings
    _raw_srcs = []
    for _sh in shots:
        _src = _sh.get("render_source") or source_video
        if _src and str(_src) not in _raw_srcs \
                and Path(str(_src)).exists():
            _raw_srcs.append(str(_src))
    if os.environ.get("MONTAGE_RAW_FLICKER") == "1":
        try:
            _t_diag = time.monotonic()
            if _raw_srcs:
                with ThreadPoolExecutor(max_workers=4) as _ex:
                    _raw = list(_ex.map(measure_flicker,
                                        _raw_srcs))
                for _src, _m in zip(_raw_srcs, _raw):
                    progress(
                        f"  [RAW-FLICKER] {Path(_src).name} "
                        f"p95={_m.get('luma_jump_p95')} "
                        f"max={_m.get('luma_jump_max')} "
                        f"ssim_min={_m.get('ssim_min')} "
                        f"frames={_m.get('frames')}")
                shot_plan["raw_flicker"] = _raw
            _render_timings["raw_flicker_diag"] = round(
                time.monotonic() - _t_diag, 2)
        except Exception as _exc:
            progress(f"  [RAW-FLICKER] failed: {_exc}")
    else:
        progress("  [RAW-FLICKER] skipped "
                 "(MONTAGE_RAW_FLICKER=1で有効)")
    try:
        _t_glitch = time.monotonic()
        # fix123: classify all sources first (parallel), then
        # select the global repair set (strong always,
        # promoted by dominant phase / span ratio), log every
        # candidate, then repair in parallel with the NVENC
        # intermediate (fix122).  fix124: effective cap 400
        # (strong+promoted first, weak fills the rest;
        # montage_19's 311 candidates ~= 140s at 0.45s/frame).
        # fix166: glitch classification cache across runs
        # (montage_39/40 both spent 37-43s classifying the
        # same cached film files with 0 repairs).  Keyed by
        # path+size+mtime; identical file = identical
        # classification, so quality/AI judgment unchanged.
        _glitch_cache = _glitch_cache_load(out_mp4)
        _glitch_hits = [0]

        def _classify_one(_src):
            _key = _glitch_cache_key(_src)
            if _key and _key in _glitch_cache:
                _hit = _glitch_cache[_key]
                _glitch_hits[0] += 1
                return _src, _hit["cls"], _hit["frames"]
            _frames = _small_gray_frames(_src)
            _cls = classify_isolated_frames(_frames)
            if _key:
                _glitch_cache[_key] = {
                    "cls": _cls, "frames": len(_frames)}
            return _src, _cls, len(_frames)
        _classified = []
        if _raw_srcs:
            with ThreadPoolExecutor(max_workers=4) as _ex:
                _classified = list(_ex.map(_classify_one,
                                           _raw_srcs))
            _glitch_cache_store(out_mp4, _glitch_cache)
            progress(
                f"  [GLITCH-CACHE] hits={_glitch_hits[0]}/"
                f"{len(_raw_srcs)}")
        _selected, _dropped = select_glitch_repair(
            [_cls for _s, _cls, _n in _classified])
        def _glitch_one(_item):
            _src, _cls, _nfr = _item[0], _item[1], _item[2]
            _new_src, _rep = repair_isolated_frames(
                _src, _item[3], progress)
            return _src, _new_src, _rep, _cls, _nfr, _item[3]
        _glitch_total = 0
        _weak_total = 0
        _promoted_total = 0
        _selected_total = 0
        _repaired_total = 0
        _per_source = []
        if _classified and not any(_selected):
            progress("  [RAW-GLITCH] selected=0 repair skipped")
        if _classified:
            _items = [(_src, _cls, _nfr, _sel)
                      for (_src, _cls, _nfr), _sel
                      in zip(_classified, _selected)]
            with ThreadPoolExecutor(max_workers=4) as _ex:
                _results = list(_ex.map(_glitch_one, _items))
            for _src, _new_src, _rep, _cls, _nfr, _sel \
                    in _results:
                _sel_set = set(_sel)
                for _c in _cls["candidates"]:
                    progress(
                        f"  [RAW-GLITCH-CAND] "
                        f"{Path(_src).name} "
                        f"frame={_c['frame']} d={_c['d']} "
                        f"span={_c['span']} "
                        f"span_ratio={_c['span_ratio']} "
                        f"phase={_c['phase']} "
                        f"dominant_phase="
                        f"{_cls['dominant_phase']} "
                        f"tier={_c['tier']} "
                        f"repair="
                        f"{'yes' if _c['frame'] in _sel_set else 'no'}")
                progress(
                    f"  [RAW-GLITCH] {Path(_src).name} "
                    f"strong={len(_cls['strong'])} "
                    f"weak={len(_cls['weak'])} "
                    f"promoted={len(_cls['promoted'])} "
                    f"selected={len(_sel)} "
                    f"phase_counts={_cls['phase_counts']} "
                    f"dominant_phase={_cls['dominant_phase']} "
                    f"hist={_cls['hist']} repaired={_rep} "
                    f"diff_mean={_cls.get('diff_mean')} "
                    f"diff_20hz_amp="
                    f"{_cls.get('diff_20hz_amp')} "
                    f"diff_20hz_ratio="
                    f"{_cls.get('diff_20hz_ratio')} "
                    f"frames={_nfr}")
                _per_source.append({
                    "source": Path(_src).name,
                    "strong": len(_cls["strong"]),
                    "weak": len(_cls["weak"]),
                    "promoted": len(_cls["promoted"]),
                    "selected": len(_sel),
                    "repaired": _rep, "frames": _nfr,
                    "phase_counts": _cls["phase_counts"],
                    "dominant_phase": _cls["dominant_phase"],
                    "hist": _cls["hist"],
                    "diff_mean": _cls.get("diff_mean"),
                    "diff_20hz_amp":
                        _cls.get("diff_20hz_amp"),
                    "diff_20hz_ratio":
                        _cls.get("diff_20hz_ratio")})
                _glitch_total += len(_cls["strong"])
                _weak_total += len(_cls["weak"])
                _promoted_total += len(_cls["promoted"])
                _selected_total += len(_sel)
                _repaired_total += _rep
                if _rep and _new_src != _src:
                    for _sh in shots:
                        if str(_sh.get("render_source")) == _src:
                            _sh["render_source"] = _new_src
        shot_plan["raw_glitch"] = {
            "detected": _glitch_total, "weak": _weak_total,
            "promoted": _promoted_total,
            "selected": _selected_total,
            "dropped_by_cap": _dropped,
            "repair_cap": GLITCH_REPAIR_CAP_EFFECTIVE,
            "repair_cap_fix123": GLITCH_REPAIR_CAP,
            "repair_est_s": round(
                _selected_total
                * GLITCH_REPAIR_SECONDS_PER_FRAME, 1),
            "repair_time_target_s":
                GLITCH_REPAIR_TIME_TARGET_S,
            "repaired": _repaired_total,
            "per_source": _per_source}
        _render_timings["glitch_detect_repair"] = round(
            time.monotonic() - _t_glitch, 2)
        progress(
            f"  [RAW-GLITCH] total strong={_glitch_total} "
            f"weak={_weak_total} "
            f"promoted={_promoted_total} "
            f"selected={_selected_total} "
            f"dropped_by_cap={_dropped} "
            f"repaired={_repaired_total} "
            f"target<={GLITCH_REPAIR_CAP_EFFECTIVE}件/"
            f"{GLITCH_REPAIR_TIME_TARGET_S:.0f}s "
            f"est={_selected_total * GLITCH_REPAIR_SECONDS_PER_FRAME:.0f}s "
            f"({_render_timings['glitch_detect_repair']}s)")
    except Exception as _exc:
        progress(f"  [RAW-GLITCH] failed: {_exc}")
    _bench = _bench_block_choice(progress)
    progress("  [GPU-PATH] decode=NVDEC(-hwaccel cuda) "
             "shot_filters=CPU(zoompan/eq/tmix) "
             f"lut={_lut_bench_choice(progress)['lut']} "
             f"xfade_scale={_bench['scale']}"
             "(same-size skipped) "
             f"intermediate_encode={_bench['encode']} "
             f"shot_scale={_bench['scale']} "
             "final_encode=NVENC(quality) bloom=half-res per-shot "
             "(global separation would drop per-shot AI "
             "bloom_opacity, not adopted)")
    # fix213: LUT audit is independent prep; run it behind
    # the serial effect_peak AI queries below, join after.
    _lut_future = None
    _lut_executor = ThreadPoolExecutor(max_workers=1)
    try:
        _lut_future = _lut_executor.submit(
            audit_luts, cfg, progress)
    except Exception as exc:
        progress(f"  [LUT] audit failed: {exc}")
    # critic 無効/0ラウンドでは批評も再レンダリングもしない
    max_rounds = (int(cfg.get("critic_max_rounds", 1))
                  if cfg.get("critic_enabled") else 0)
    # fix192: critic max 2 render rounds total (round 1 +
    # one boosted re-render).  montage_44 ran 3 rounds
    # (revert-check extra round 152s).  Env override keeps
    # the old behaviour available for A/B.
    if os.environ.get("MONTAGE_CRITIC_ROUNDS"):
        max_rounds = min(max_rounds, int(
            os.environ["MONTAGE_CRITIC_ROUNDS"]))
    # fix225: critic one round only; env/config may only
    # lower it (0 = off), never raise it to a second round.
    # The one boosted re-render after that single critic
    # evaluation still runs (render round 2, cache reuse).
    max_rounds = min(max_rounds, 1)
    # fix145: one extra partial round may run when post-rerender
    # evaluation reverts non-improved reselects.
    _final_round = max_rounds
    _revert_checked = False
    if max_rounds <= 0:
        shot_plan["critic"] = {
            "enabled": False, "model": cfg.get("vlm_model"),
            "status": "DISABLED",
            "evaluated": 0, "changed": 0, "rerender": False,
            "error": "disabled", "evaluations": {},
        }
    # fix164: shots not judged after filming (recording /
    # multiangle sources) are judged here, before any render
    # round, on their raw source segment.
    _t_ep = time.monotonic()
    # fix213: probe source durations in parallel (ffmpeg
    # prep); AI queries in _judge_effect_peak stay serial
    # (Ollama director/critic never both loaded).
    _ep_pending = [_sh for _sh in shots
                   if _sh.get("effect_peak") is None]
    _ep_durs = {}
    if len(_ep_pending) > 1:
        def _probe_one(_sh):
            _s, _d, _a = _shot_source(_sh)
            if not _d:
                _d = (_probe_video_info(_s) or {}).get(
                    "duration")
            return id(_sh), _d
        with ThreadPoolExecutor(
                max_workers=min(4, len(_ep_pending))) as _ex:
            for _k, _d in _ex.map(_probe_one, _ep_pending):
                _ep_durs[_k] = _d
    for _sh in _ep_pending:
        _src, _src_dur, _src_audio = _shot_source(_sh)
        _judge_effect_peak(
            _sh, _src, cfg, music, progress,
            source_duration=_ep_durs.get(id(_sh)) or _src_dur,
            keep_alive=-1)
    _render_timings["effect_peak"] = round(
        time.monotonic() - _t_ep, 2)
    _render_timings["effect_peak_detect"] = round(sum(
        float((_sh.get("effect_peak") or {}).get(
            "detect_s") or 0.0) for _sh in shots), 2)
    if _lut_future is not None:
        try:
            shot_plan["lut_audit"] = _lut_future.result()
        except Exception as exc:
            progress(f"  [LUT] audit failed: {exc}")
        _lut_executor.shutdown(wait=False)
    # fix169: beat-sync measurement report (log +
    # direction.json; measurement only, no edit change).
    try:
        from . import effect_peak as _ep169
    except Exception:
        import effect_peak as _ep169  # type: ignore
    try:
        _bsr = _ep169.beat_sync_report(
            shots, music.get("beats") or [],
            music.get("downbeats") or [])
        shot_plan["beat_sync_report"] = _bsr
        progress(
            f"  [BEAT_SYNC_REPORT] ref={_bsr['reference']} "
            f"kill mean_abs={_bsr['kill']['mean_abs_ms']}ms "
            f"max_abs={_bsr['kill']['max_abs_ms']}ms "
            f"(n={_bsr['kill']['count']}) "
            f"peak mean_abs="
            f"{_bsr['effect_peak']['mean_abs_ms']}ms "
            f"max_abs={_bsr['effect_peak']['max_abs_ms']}ms "
            f"(n={_bsr['effect_peak']['count']}) "
            f"per_shot={[(r['shot_id'], r['kill_offset_ms'], r['peak_offset_ms']) for r in _bsr['shots']]}")
    except Exception as _bsr_exc:
        progress(f"  [BEAT_SYNC_REPORT] skipped: {_bsr_exc}")
    if cfg.get("ai_required"):
        _mask_bad218 = [
            sh.get("shot_id") for sh in shots
            if isinstance(sh, dict)
            and not sh.get(
                "ai_transition_mask_dropped_incomplete")
            and (
                sh.get("ai_transition_mask") not in
                _VALID_TRANSITION_MASKS218
                or _safe_float(sh.get(
                    "ai_transition_mask_seconds")) is None
                or _safe_float(sh.get(
                    "ai_transition_mask_strength")) is None)]
        if _mask_bad218:
            raise RuntimeError(
                "fix218 transition_mask AIフィールド欠落 "
                f"{_mask_bad218} のため描画しません"
                "（演出判断はAI必須、プログラム補完なし）")
    try:
        _tmp_ctx = tempfile.TemporaryDirectory(
            prefix="montage-", ignore_cleanup_errors=True)
    except TypeError:  # Python 3.9 以前
        _tmp_ctx = tempfile.TemporaryDirectory(prefix="montage-")
    with _tmp_ctx as tmp:
        tmp = Path(tmp)
        final_path = out_mp4
        # fix153 P5: shot-render cache retained across ALL
        # rounds (was previous-round only; reverting to
        # round-1 techniques re-rendered, montage_33
        # round 3 shot-005 = 105s).
        _render_cache = {}
        _xfade_cache = {}  # fix213 identity -> graded path
        # fix153 P1: assembled game track cache across rounds.
        _game_track_cache = {}
        # fix153 P4: audio mix deferred until a round is
        # known final.  Intermediate rounds feed only the
        # critic / revert evaluation, which extract frames;
        # _mix_bgm_with_game_audio copies the video stream
        # (-c:v copy), so graded frames are identical to
        # the mixed file's frames.  xfade/grade still run
        # every round (critic visual input unchanged).
        _pending_mix = None

        def _finalize_pending_mix():
            nonlocal _pending_mix, final_path
            if _pending_mix is None:
                return final_path
            _pm = _pending_mix
            _pending_mix = None
            _t_mix = time.monotonic()
            progress("  mixing BGM + game audio...")
            _mcfg = dict(_pm["cfg"])
            _game_track = None
            try:
                _gt_future218 = _pm.get(
                    "game_track_future")
                if _gt_future218 is not None:
                    # fix218: built in parallel with the
                    # xfade/critic wait (ffmpeg audio only,
                    # no Ollama), joined here.
                    _game_track, _gt_diag = \
                        _gt_future218.result()
                    _gt_ex218 = _pm.get(
                        "game_track_executor")
                    if _gt_ex218 is not None:
                        _gt_ex218.shutdown(wait=False)
                    progress(
                        "  [SPEED218] game_track overlap "
                        "joined at final mix")
                else:
                    _game_track, _gt_diag = \
                        _build_game_audio_track_cached(
                            _game_track_cache, _pm["shots"],
                            _pm["rendered"],
                            _pm["transitions"],
                            tmp / f"game_track_r"
                            f"{_pm['round']}.wav",
                            progress=progress)
                _diag = dict(
                    _mcfg.get("game_audio_diag") or {})
                _diag.update(_gt_diag)
                if _game_track:
                    _diag["mode"] = _diag.get("mode") or \
                        "process_loopback"
                _mcfg["game_audio_diag"] = _diag
            except Exception as _gt_exc:
                _degraded222(
                    "game_track_bgm_only",
                    f"track build failed: {_gt_exc}",
                    progress)
            final_path = _mix_bgm_with_game_audio(
                _pm["graded"], audio_file, out_mp4, _mcfg,
                music, progress=progress,
                game_track=_game_track)
            _render_timings["bgm_mix"] = round(
                _render_timings.get("bgm_mix", 0.0)
                + time.monotonic() - _t_mix, 2)
            return final_path

        for round_idx in range(max_rounds + 2):
            _t_round = time.monotonic()
            progress(
                f"  [RENDER] round {round_idx + 1}/"
                f"{max_rounds + 1}")
            rendered_by_idx = {}
            _round_dir = tmp / f"round{round_idx}"
            _round_dir.mkdir(exist_ok=True)
            _reused = 0
            for i, shot in enumerate(shots):
                _hit = _render_cache_lookup(
                    _render_cache, i, shot, _shot_cfg)
                if _hit:
                    rendered_by_idx[i] = _hit
                    _reused += 1
            if round_idx > 0:
                progress("  [ROUND2] "
                         f"round2_shots={len(shots)-_reused} "
                         f"changed={len(shots)-_reused} "
                         f"reused={_reused}/{len(shots)}")
            if round_idx == 0:
                _pf = shot_plan.get("_prerender_futures") or {}
                _gate = shot_plan.pop("_prerender_gate", None)
                if _gate is not None:
                    _gate.open()
                _pipe_used = 0
                for _pi, _entry in list(_pf.items()):
                    if _pi in rendered_by_idx or \
                            _pi >= len(shots):
                        continue
                    try:
                        _fut, _phash, _psrc = _entry
                        _idx, _path, _dur, _ha, _err = \
                            _fut.result()
                        _fence = shot_plan.get(
                            "_generation_fence")
                        if _fence is not None:
                            _sid = str(shots[_pi].get(
                                "shot_id"))
                            _accepted = _fence.record(
                                f"{_sid}:prerender", 1,
                                not _err, str(_err or "")[:120])
                            progress(
                                f"  [FENCE] {_sid} prerender "
                                f"ok={not _err} "
                                f"accepted={_accepted}")
                        _reuse, _why = (
                            _prerender_reuse_decision(
                                _phash, shots[_pi],
                                _shot_cfg)
                            if isinstance(_phash, dict)
                            else (False, "legacy_entry"))
                        if _err:
                            _why = f"prerender_error:{_err}"
                        elif not (_path and Path(
                                str(_path)).exists()):
                            _why = "prerender_file_missing"
                        if (not _err and _path
                                and Path(str(_path)).exists()
                                and _reuse):
                            rendered_by_idx[_pi] = (_path, _dur)
                            _pipe_used += 1
                        else:
                            progress(
                                "  [PIPELINE] 先行render不採用 "
                                f"{shots[_pi].get('shot_id')} "
                                f"reason={_why}（通常render）")
                    except Exception as _pex:
                        progress(
                            "  [PIPELINE] 先行render失敗"
                            f"（通常render）: {_pex}")
                if _pf:
                    progress(
                        f"  [PIPELINE] 先行render再利用 "
                        f"{_pipe_used}/{len(_pf)} shots")
                _pexec = shot_plan.pop(
                    "_prerender_executor", None)
                shot_plan.pop("_prerender_futures", None)
                if _pexec is not None:
                    # fix143: wait for prerender GPU work to
                    # finish; shutdown(wait=False) left NVENC
                    # workers running into the final xfade
                    # encode (access-violation combo).
                    _pexec.shutdown(wait=True)
            progress(
                f"  [CACHE] round={round_idx + 1} "
                f"render_hit={_reused}/{len(shots)} "
                f"rate={_cache_hit_rate(_reused, len(shots))}")
            if _reused:
                progress(f"  [RENDER] critic再利用: "
                         f"{_reused}/{len(shots)} shots "
                         f"(未boost分は再描画しない)")
            workers = max(
                1, min(16, int(cfg.get("parallel_workers", 1))))
            if shots:
                workers = min(workers, len(shots))
            with ThreadPoolExecutor(
                    max_workers=workers) as ex:
                futures = {}
                for i, shot in enumerate(shots):
                    if i in rendered_by_idx:
                        continue
                    src, src_dur, src_audio = _shot_source(shot)
                    futures[ex.submit(
                        _render_one_shot_worker,
                        shot, i, src, _shot_cfg, _round_dir,
                        fps, src_dur, src_audio)] = i
                for fut in as_completed(futures):
                    try:
                        idx, path, dur_s, ha, err = fut.result()
                    except Exception as exc:
                        idx = futures[fut]
                        path, dur_s, err = None, 0.0, str(exc)
                    if err:
                        err_lines = str(err).splitlines()
                        progress(
                            f"  shot {idx + 1} FAILED: "
                            f"{(err_lines[0] if err_lines else '')[:160]}")
                        # fix138: no black placeholder; the
                        # shot is excluded below and the
                        # montage recomposed without it.
                    else:
                        rendered_by_idx[idx] = (path, dur_s)
                        progress(
                            f"  shot {idx + 1}/{len(shots)} "
                            f"({dur_s:.2f}s)")
            if len(rendered_by_idx) < len(shots):
                _excluded = [
                    shots[i].get("shot_id")
                    for i in range(len(shots))
                    if i not in rendered_by_idx]
                _degraded222(
                    "shot_excluded",
                    f"failed shots excluded, kill missing "
                    f"in finished video: {_excluded}",
                    progress)
                shots = [shots[i] for i in range(len(shots))
                         if i in rendered_by_idx]
                shot_plan["shots"] = shots
                rendered_by_idx = {
                    new_i: rendered_by_idx[old_i]
                    for new_i, old_i in enumerate(
                        sorted(rendered_by_idx))}
                # indices shifted; cached keys are stale.
                _render_cache = {}
            # fix202: probe every rendered clip before xfade;
            # an invalid prerender (montage_48 shot-001.mp4
            # invalid data) is re-rendered once via the normal
            # worker, and only excluded if still invalid.
            for _vi in sorted(list(rendered_by_idx)):
                _vp, _vd = rendered_by_idx[_vi]
                _vinfo = _probe_video_info(_vp)
                _vdur = 0.0
                if isinstance(_vinfo, dict):
                    _vdur = _safe_float(
                        _vinfo.get("video_duration")
                        or _vinfo.get("duration"), 0.0)
                if _vdur > 0.05:
                    continue
                progress(
                    "  [RENDER] fix202 invalid rendered clip "
                    f"{shots[_vi].get('shot_id')}: {_vp} "
                    f"probe_dur={_vdur}; re-rendering once")
                _vsrc, _vsrc_dur, _vsrc_audio = \
                    _shot_source(shots[_vi])
                _ri, _rp, _rd, _rha, _rerr = \
                    _render_one_shot_worker(
                        shots[_vi], _vi, _vsrc, _shot_cfg,
                        _round_dir, fps, _vsrc_dur,
                        _vsrc_audio)
                _rinfo = _probe_video_info(_rp) if _rp else None
                _rdur = _safe_float(
                    (_rinfo or {}).get("video_duration")
                    or (_rinfo or {}).get("duration"), 0.0) \
                    if isinstance(_rinfo, dict) else 0.0
                if not _rerr and _rp and _rdur > 0.05:
                    rendered_by_idx[_vi] = (_rp, _rd)
                else:
                    progress(
                        "  [RENDER] fix202 re-render still "
                        f"invalid, excluding "
                        f"{shots[_vi].get('shot_id')}: {_rerr}")
                    del rendered_by_idx[_vi]
            if len(rendered_by_idx) < len(shots):
                _excluded2 = [
                    shots[i].get("shot_id")
                    for i in range(len(shots))
                    if i not in rendered_by_idx]
                _degraded222(
                    "shot_excluded_invalid",
                    f"invalid clips excluded: {_excluded2}",
                    progress)
                _keep = sorted(rendered_by_idx)
                shots = [shots[i] for i in _keep]
                shot_plan["shots"] = shots
                rendered_by_idx = {
                    new_i: rendered_by_idx[old_i]
                    for new_i, old_i in enumerate(_keep)}
                _render_cache = {}
            rendered = [
                rendered_by_idx[i] for i in range(len(shots))
                if i in rendered_by_idx]
            if round_idx == 0:
                _effect_peak_qa(shots, rendered_by_idx, cfg,
                                progress)
            if not rendered:
                raise RuntimeError("全ショットが失敗しました。")
            for _ci in rendered_by_idx:
                if _ci < len(shots):
                    _render_cache_store(
                        _render_cache, _ci, shots[_ci],
                        _shot_cfg,
                        rendered_by_idx[_ci][0],
                        rendered_by_idx[_ci][1])
            _t_shots = time.monotonic() - _t_round
            _render_timings["shots"] = round(
                _render_timings.get("shots", 0.0) + _t_shots, 2)
            video_only = tmp / f"video_only_r{round_idx}.mp4"
            progress("  xfade transitions + fades + grading "
                     "(fix113: 1 encode)...")
            # fix101: execute the AI output/edit plan (fades,
            # per-boundary transitions); absent = previous rules
            _out_plan = shot_plan.get("ai_output_plan") \
                if isinstance(shot_plan.get("ai_output_plan"), dict) \
                else {}
            _transitions = [
                (sh.get("ai_transition"),
                 sh.get("ai_transition_seconds"),
                 sh.get("ai_transition_mask"),
                 sh.get("ai_transition_mask_seconds"),
                 sh.get("ai_transition_mask_strength"))
                if isinstance(sh, dict)
                else (None, None, None, None, None)
                for sh in shots[1:]]
            if round_idx == 0:
                progress(
                    "  [TRANSITION-MASK] boundaries="
                    + str([(t[2], t[3], t[4])
                           for t in _transitions]))
            # fix139: declared neg_no_xfade executes as
            # hard cuts (concat path in _xfade_chain).
            _negp = ((shot_plan.get("ai_master") or {})
                     .get("neg_profile") or [])
            if "neg_no_xfade" in _negp:
                # hard cuts, but the AI mask still masks
                # the cut (that is its purpose)
                _transitions = [
                    ("cut", 0.0) + tuple(t[2:])
                    for t in _transitions]
                progress("  [RENDER] neg_no_xfade: "
                         "hard-cut concat (xfadeなし)")
            if _safe_float(_out_plan.get("beat_pulse")) is not None:
                cfg = dict(cfg)
                cfg["ai_beat_pulse"] = _out_plan["beat_pulse"]
            # fix110: final bloom follows the AI per-shot bloom
            # choices instead of a program cfg opacity.
            _blooms = [float(sh["ai_bloom_opacity"])
                       for sh in shots if isinstance(sh, dict)
                       and isinstance(sh.get("ai_bloom_opacity"),
                                      (int, float))]
            if _blooms:
                cfg = dict(cfg)
                cfg["bloom_opacity"] = round(
                    sum(_blooms) / len(_blooms), 3)
            # fix130 finale_style execution: a lingering /
            # hero-hold / pull-back finale closes quietly
            # (LTK credits + hero tracking), so its fade-out
            # floor is longer; climax keeps the AI fade as-is.
            # fix210: no finale fade floor; fades prohibited.
            # fix218 speed: start the game-audio track
            # build now; it depends only on rendered
            # durations + transitions, not on the graded
            # video, so it overlaps the xfade encode and
            # the critic Ollama wait instead of running
            # serially at final mix.  Deep-copied inputs:
            # critic may mutate shots for the next round
            # (that round submits its own build; the cache
            # keeps both).  Audio ffmpeg only -- director
            # and critic Ollama models are never loaded
            # together by this.
            _gt_future218 = None
            _gt_exec218 = None
            if audio_file:
                try:
                    _gt_exec218 = ThreadPoolExecutor(
                        max_workers=1)
                    _gt_future218 = _gt_exec218.submit(
                        _build_game_audio_track_cached,
                        _game_track_cache,
                        copy.deepcopy(shots),
                        list(rendered),
                        list(_transitions),
                        tmp / f"game_track_r{round_idx}.wav",
                        progress)
                except Exception as _gt_exc218:
                    progress(
                        "  [SPEED218] game_track overlap "
                        f"submit failed: {_gt_exc218}")
                    _gt_future218 = None
            _t_xfade = time.monotonic()
            _grade_deltas = [
                sh.get("critic_grade_delta")
                if isinstance(sh, dict) else None
                for sh in shots]
            _xf_id = _xfade_identity(
                rendered, _transitions, _grade_deltas, cfg)
            _xf_hit = _xfade_cache.get(_xf_id)
            if _xf_hit and Path(_xf_hit).exists():
                import shutil as _shutil
                _shutil.copyfile(_xf_hit, video_only)
                progress(
                    "  [CACHE] xfade_grade identity hit, "
                    "reused (no re-encode)")
            else:
              _xfade_chain(
                rendered, video_only, XFADE_DURATION,
                transition="dip_finale",
                fade_in=0.0,
                fade_out=0.0,
                has_audio=has_audio,
                transitions=_transitions,
                grade=(cfg, music.get("beats") or [], fps),
                grade_deltas=_grade_deltas)
              _xfade_cache[_xf_id] = str(video_only)
            _render_timings["xfade_grade"] = round(
                _render_timings.get("xfade_grade", 0.0)
                + time.monotonic() - _t_xfade, 2)
            graded = video_only
            _joined = _probe_video_info(graded)
            _shots_sum = sum(d for _, d in rendered)
            progress(
                f"  [RENDER_TIMING] round={round_idx + 1} "
                f"shots={_t_shots:.1f}s reused={_reused} "
                f"xfade_grade={time.monotonic() - _t_xfade:.1f}s "
                f"shots_sum={_shots_sum:.2f}s "
                f"joined_dur="
                f"{(_joined or {}).get('duration')}s "
                f"segment_dur={music.get('duration')}s")
            # fix153 P4: critic / black-check / revert
            # evaluation read the graded video directly
            # (identical video stream; mix is -c:v copy).
            # The BGM+game mix runs once, when the round
            # is known final (_finalize_pending_mix).
            round_out = str(graded)
            if audio_file:
                _op = shot_plan.get("ai_output_plan") \
                    if isinstance(
                        shot_plan.get("ai_output_plan"), dict) else {}
                if _op:
                    cfg = dict(cfg)
                    # fix210: ducking/fades never executed.
                    cfg["ai_sfx_ducking"] = "none"
                    cfg["fade_in_seconds"] = 0.0
                    cfg["fade_out_seconds"] = 0.0
                    for _k in ("bgm_volume", "game_volume"):
                        if _safe_float(_op.get(_k)) is not None:
                            cfg[_k] = _op[_k]
                    cfg = _sanitize_cfg(cfg)
                cfg = dict(cfg)
                cfg["ai_skill_audio_events"] = \
                    _skill_audio_events(shots)
                _pending_mix = {
                    "graded": str(graded),
                    "cfg": dict(cfg),
                    "shots": copy.deepcopy(shots),
                    "rendered": list(rendered),
                    "transitions": list(_transitions),
                    "round": round_idx,
                    "game_track_future": _gt_future218,
                    "game_track_executor": _gt_exec218,
                }
                final_path = str(graded)
                progress(
                    "  [RENDER] audio mix deferred "
                    f"(round {round_idx + 1}; critic uses "
                    "graded frames, mix once at final)")
            else:
                _pending_mix = None
                if round_idx >= _final_round:
                    if not _is_same_path(graded, out_mp4):
                        shutil.copyfile(str(graded), out_mp4)
                    final_path = out_mp4
                else:
                    final_path = round_out
            _final_info = _probe_video_info(final_path)
            progress(
                f"  [RENDER_TIMING] round={round_idx + 1} "
                f"total={time.monotonic() - _t_round:.1f}s "
                f"final_dur="
                f"{(_final_info or {}).get('duration')}s")
            if round_idx >= _final_round:
                # fix145: evaluate reselected shots on the
                # rerendered video; revert non-improved ones and
                # run one extra partial round (hash reuse).
                _reselected = [
                    sh for sh in shots
                    if sh.get("critic_reselected")]
                # fix225: revert re-evaluation would be a
                # second critic evaluation; with one critic
                # round it never runs.
                if (_reselected and not _revert_checked
                        and max_rounds > 1):
                    _revert_checked = True
                    try:
                        from . import video_critic as _vc
                        _t_ev = time.monotonic()
                        _ev_after = _vc.evaluate_shots_only(
                            shot_plan, final_path, cfg, tmp,
                            progress=progress)
                        _render_timings["critic_revert_eval"] = \
                            round(time.monotonic() - _t_ev, 2)
                        _reverted, _imp = \
                            _vc.revert_non_improved_reselects(
                                shot_plan, _ev_after,
                                progress=progress)
                        if isinstance(
                                shot_plan.get("critic"), dict):
                            shot_plan["critic"][
                                "vividness_improvement_rate"] = _imp
                            shot_plan["critic"]["reverted_shots"] = \
                                _reverted
                        if _reverted and round_idx < 1:
                            _final_round += 1
                            progress(
                                "  [CRITIC-REVERT] extra partial "
                                f"round for {_reverted}")
                            continue
                    except Exception as _exc:
                        progress(
                            f"  [CRITIC-REVERT] skipped ({_exc})")
                # fix138: final round is the output.  The old
                # loop ran the critic again here, reselected
                # 7 shots, then ended without re-rendering
                # (montage_27) -- wasted inference and the
                # reselect never reached the video.
                _finalize_pending_mix()
                # fix183: classify black segments (head/tail
                # fade is intentional; middle is a defect).
                try:
                    _bsegs = _black_segments(
                        final_path, min_dur=0.05)
                    _bdur = _safe_float(
                        (_probe_video_info(final_path)
                         or {}).get("duration"), 0.0)
                    _bcls = _classify_black_segments(
                        _bsegs, _bdur)
                    shot_plan["black_segments"] = {
                        k: [list(x) for x in v]
                        for k, v in _bcls.items()}
                    progress(
                        f"  [BLACK_SEGMENTS] {_bcls}")
                    if _bcls["middle"]:
                        progress(
                            "  [BLACK_SEGMENTS] WARNING "
                            "middle black segments "
                            f"{_bcls['middle']}")
                except Exception as _bexc:
                    progress(
                        f"  [BLACK_SEGMENTS] skipped {_bexc}")
                _black = _black_shot_ids(final_path, shots)
                if _black:
                    raise RuntimeError(
                        "黒画面のショットを検出したため完成扱い"
                        f"にせず中止しました: {_black}")
                if os.environ.get(
                        "MONTAGE_RAW_FLICKER") != "1":
                    break
                _t_diag = time.monotonic()
                _fl = measure_flicker(final_path)
                _render_timings["flicker_diag"] = round(
                    time.monotonic() - _t_diag, 2)
                # fix118: map jump frames to shots (fps grid) so
                # the next run splits pulse/flash shots from
                # filming-source flicker without re-measurement.
                _jump_shots = []
                for _jf in _fl.get("jump_frames") or []:
                    _jt = _jf / max(1, fps)
                    _owner = next(
                        (sh.get("shot_id") for sh in shots
                         if _safe_float(sh.get("output_start"), 0.0)
                         <= _jt < _safe_float(
                             sh.get("output_end"), 0.0)), None)
                    _jump_shots.append((_jf, _owner))
                _fl["jump_shots"] = _jump_shots
                progress(f"  [FLICKER] {_fl} "
                         "(target luma_jump_p95<=0.05)")
                shot_plan["flicker"] = _fl
                break
            _black = _black_shot_ids(round_out, shots)
            if _black:
                raise RuntimeError(
                    "黒画面のショットを検出したためcriticに"
                    f"渡さず中止しました: {_black}")
            progress("  [CRITIC] evaluating rendered video...")
            _t_critic = time.monotonic()
            try:
                from . import video_critic
                critic_result, changed = \
                    video_critic.critic_round(
                        shot_plan, round_out, cfg, tmp,
                        progress=progress)
                _cand = None
                if isinstance(critic_result, dict) and \
                        isinstance(critic_result.get("shots"),
                                   list):
                    _cand = critic_result["shots"]
                elif isinstance(critic_result, list):
                    _cand = critic_result
                _cand = [sh for sh in (_cand or [])
                         if isinstance(sh, dict)][:200]
                if not _cand:
                    raise ValueError("critic returned no shots")
                if isinstance(critic_result, dict):
                    shot_plan = critic_result
                new_shots = _cand
                changed = _safe_int(changed, 0)
            except Exception as exc:
                # Ollama停止/批評失敗でも完成動画はそのまま出す
                progress(f"  [CRITIC] skipped ({exc})")
                shot_plan["critic"] = {
                    "enabled": True,
                    "model": cfg.get("vlm_model"),
                    "status": "UNAVAILABLE",
                    "evaluated": 0, "changed": 0, "rerender": False,
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                    "evaluations": {},
                }
                new_shots, changed = shots, 0
            # fix105: critic (AI評価) が評価できなければ完成扱いに
            # しない。出力ファイルへはまだ置いていない段階で止める。
            if cfg.get("ai_required"):
                _crit = shot_plan.get("critic") or {}
                _expected = sum(
                    1 for _sh in (shot_plan.get("shots") or [])
                    if isinstance(_sh, dict)
                    and _sh.get("ai_tier") != "quiet")
                if int(_crit.get("evaluated") or 0) < _expected:
                    raise RuntimeError(
                        "AI評価 (critic) が全ショットを評価"
                        "できなかったため完成扱いにせず中止"
                        f"しました evaluated="
                        f"{_crit.get('evaluated')}/{_expected} "
                        f"error={_crit.get('error') or ''} "
                        "(fix210 partial evaluation)")
                if int(_crit.get("evaluated") or 0) <= 0:
                    _vlm = cfg.get("vlm_model") or \
                        DEFAULT_CONFIG["vlm_model"]
                    raise RuntimeError(
                        "AI評価 (critic) が評価できなかったため、"
                        "クリップを完成扱いにせず中止しました "
                        f"(model={_vlm}): "
                        f"{_crit.get('error') or 'evaluated=0'}。"
                        f"Ollama/{_vlm}を確認してください。")
            # fix125: critic AI inference was invisible
            # inside render; record it (also on failure).
            _render_timings["critic"] = round(
                _render_timings.get("critic", 0.0)
                + time.monotonic() - _t_critic, 2)
            shots = new_shots
            # fix145: critic gave abstract adjustments only;
            # director (text AI, VLM now unloaded) re-chooses
            # technique ids.  Failure keeps originals.
            try:
                from . import video_critic as _vc2
                _dir_changed, _dir_diag = \
                    _vc2.apply_director_reselect(
                        shot_plan, cfg, progress=progress)
                if _dir_changed:
                    changed += _dir_changed
                    shots = shot_plan.get("shots") or shots
                if isinstance(shot_plan.get("critic"), dict):
                    shot_plan["critic"].update(_dir_diag)
            except Exception as _exc:
                progress(
                    f"  [DIRECTOR-RESELECT] skipped ({_exc})")
                if cfg.get("ai_required"):
                    raise RuntimeError(
                        "director reselect failed; not "
                        "completing with un-reselected plan "
                        f"(fix210): {_exc}") from _exc
            if changed == 0:
                if isinstance(shot_plan.get("critic"), dict):
                    shot_plan["critic"]["rerender"] = False
                progress("  [CRITIC] no shots boosted")
                # fix153: this round is final after all;
                # run the deferred mix now (never ship the
                # video-only graded file).
                _finalize_pending_mix()
                if not _is_same_path(final_path, out_mp4):
                    try:
                        Path(out_mp4).parent.mkdir(
                            parents=True, exist_ok=True)
                    except OSError:
                        pass
                    try:
                        Path(final_path).replace(out_mp4)
                        final_path = out_mp4
                    except OSError:
                        try:
                            shutil.copyfile(final_path, out_mp4)
                            final_path = out_mp4
                        except OSError:
                            # ロック時は別名で残す
                            _op = Path(out_mp4)
                            for _i in range(1, 10):
                                _alt = _op.with_name(
                                    f"{_op.stem}_{_i}"
                                    f"{_op.suffix or '.mp4'}")
                                try:
                                    shutil.copyfile(
                                        final_path, _alt)
                                    final_path = str(_alt)
                                    break
                                except OSError:
                                    continue
                break
            progress(f"  [CRITIC] {changed} shots boosted, "
                     f"re-rendering...")
            if isinstance(shot_plan.get("critic"), dict):
                shot_plan["critic"]["rerendered"] = True
            shot_plan["shots"] = shots
    return final_path


def analyze_music(audio_file):
    try:
        _exists = bool(audio_file) and \
            isinstance(audio_file, (str, os.PathLike)) and \
            Path(audio_file).is_file()
    except (OSError, ValueError):
        _exists = False
    if not _exists:
        return {"bpm": 120.0, "beats": [], "downbeats": [],
                "energy_curve": [0.5], "duration": 0.0,
                "engine": "none", "cache_hit": False}
    cache_file = None
    try:
        cache_dir = (Path.home() / ".cache" / "montage_studio"
                     / "music_analysis")
        cache_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        cache_dir = None
    try:
        if cache_dir is None:
            raise OSError("no cache dir")
        st = Path(str(audio_file)).stat()
        h = hashlib.sha256()
        h.update(str(Path(str(audio_file)).resolve()).encode(
            "utf-8", errors="replace"))
        h.update(str(st.st_size).encode())
        h.update(str(int(st.st_mtime)).encode())
        cache_key = h.hexdigest()[:16]
        cache_file = cache_dir / f"{cache_key}.json"
        if cache_file.is_file():
            try:
                cached = json.loads(
                    cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and \
                        cached.get("schema") == "MUSIC_ANALYSIS_V2":  # fix110: V1 BPM capped at 60
                    data = cached.get("data")
                    if isinstance(data, dict):
                        beats = _float_list(
                            data.get("beats"), sort=True)
                        if beats:
                            data["beats"] = beats[:100000]
                            data["downbeats"] = _float_list(
                                data.get("downbeats"),
                                sort=True)[:100000]
                            data["energy_curve"] = _float_list(
                                data.get("energy_curve"))[:100000]
                            data["duration"] = max(
                                0.0, _safe_float(
                                    data.get("duration"), 0.0))
                            data["bpm"] = _safe_float(
                                data.get("bpm"), 120.0)
                            data["cache_hit"] = True
                            return data
            except Exception as _exc:
                _except_log("music_analysis_cache_read",
                            _exc, once=True)
    except Exception:
        cache_file = None
    result = None
    try:
        from .beat_this_env import analyze_via_worker, status
        _status = status()
        if isinstance(_status, dict) and \
                _status.get("state") == "ready":
            # fix110: Beat This! WAV loader cannot read mp3
            # ("file does not start with RIFF id", measured on
            # KICK BACK.mp3) and the failure was swallowed into
            # the BPM-60 heuristic.  Convert to temp WAV first.
            _bt_path = str(audio_file)
            _bt_tmp = None
            if Path(_bt_path).suffix.lower() != ".wav":
                _fd, _bt_tmp = tempfile.mkstemp(
                    prefix="montage-beat-", suffix=".wav")
                os.close(_fd)
                subprocess.run(
                    [FFMPEG, "-y", "-hide_banner", "-nostats",
                     "-i", _bt_path, "-ac", "1", "-ar", "22050",
                     _bt_tmp],
                    check=True, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE, timeout=300)
                _bt_path = _bt_tmp
            try:
                beats, downbeats, _ = analyze_via_worker(_bt_path)
            finally:
                if _bt_tmp:
                    try:
                        os.unlink(_bt_tmp)
                    except OSError:
                        pass
            beats = _float_list(beats, sort=True)[:100000]
            downbeats = _float_list(
                downbeats, sort=True)[:100000]
            if beats:
                total = _audio_duration(audio_file)
                result = {
                    "bpm": _bpm_from_beats(beats),
                    "beats": beats,
                    "downbeats": downbeats or [],
                    "energy_curve": _energy_curve(audio_file, total),
                    "duration": total,
                    "engine": "beat_this",
                    "cache_hit": False,
                }
    except Exception as _exc:
        # cause of the heuristic fallback below (fix222
        # degraded note names the fallback, not the cause)
        _except_log("beat_this_analyze_failed", _exc)
    if result is None:
        total = _audio_duration(audio_file)
        energy = _energy_curve(audio_file, total)
        # fix110: the 2Hz energy curve cannot represent a beat
        # faster than 60 BPM (min peak gap 1 sample = 0.5s), so
        # KICK BACK measured BPM 60 and every beat-sync was off.
        # Measure tempo from a 100Hz onset envelope instead.
        bpm, phase = _onset_bpm(audio_file, total)
        if bpm is None:
            bpm, phase = _estimate_bpm(energy), 0.0
        period = 60.0 / max(bpm, 20.0)
        beats, t = [], float(phase or 0.0)
        total = max(0.0, min(total, 4 * 3600.0))
        while t < total and len(beats) < 100000:
            beats.append(round(t, 3))
            t += period
        result = {
            "bpm": bpm, "beats": beats,
            "downbeats": beats[::4],
            "energy_curve": energy,
            "duration": total,
            "engine": "heuristic",
            "cache_hit": False,
        }
        _degraded222(
            "music_heuristic",
            "beat_this unavailable; heuristic beat grid "
            "used and cached")
    if cache_file is not None:
        try:
            # 並行実行でキャッシュが壊れないよう原子的に書く
            _tmp_cache = cache_file.with_name(
                f"{cache_file.name}.{os.getpid()}.tmp")
            _tmp_cache.write_text(
                json.dumps({"schema": "MUSIC_ANALYSIS_V2",
                            "data": result},
                           ensure_ascii=False),
                encoding="utf-8")
            os.replace(_tmp_cache, cache_file)
        except Exception as _exc:
            _except_log("music_analysis_cache_write", _exc,
                        once=True)
    return result


def _audio_duration(audio_file):
    try:
        p = subprocess.run(
            [FFPROBE, "-v", "quiet", "-show_entries",
             "format=duration", "-of", "csv=p=0",
             str(audio_file)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
    except Exception as _exc:
        _except_log("audio_duration_probe", _exc, once=True)
        return 60.0
    dur = _safe_float((p.stdout or "").strip())
    if dur is None or dur < 0:
        return 60.0
    return min(dur, 4 * 3600.0)


def _energy_curve(audio_file, total):
    total = max(0.0, min(_safe_float(total, 0.0), 4 * 3600.0))
    try:
        p = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats",
             "-i", str(audio_file),
             "-af", "astats=metadata=1:reset=22050,"
                    "ametadata=print:key=lavfi.astats.Overall."
                    "RMS_level",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=600,
            encoding="utf-8", errors="replace")
        stderr_text = p.stderr or ""
        if p.returncode:
            _except_log(
                "energy_curve_decode_rc",
                RuntimeError(f"ffmpeg rc={p.returncode}"),
                once=True)
    except Exception as _exc:
        _except_log("energy_curve_decode", _exc, once=True)
        stderr_text = ""
    vals = []
    for line in stderr_text.splitlines():
        m = re.search(r"RMS_level=(-inf|nan|[-0-9.]+)", line)
        if m:
            if m.group(1) == "-inf":
                vals.append(-120.0)  # 無音区間を落とさない
                continue
            v = _safe_float(m.group(1))
            if v is not None:
                vals.append(v)
    if not vals:
        return [0.5] * max(1, int(total * 2))
    lo, hi = min(vals), max(vals)
    span = max(1e-6, hi - lo)
    norm = [(v - lo) / span for v in vals]
    target = max(1, int(total * 2))
    if len(norm) >= target:
        return norm[:target]
    return [norm[min(len(norm) - 1,
                     int(i * len(norm) / max(1, target)))]
            for i in range(target)]


def _bpm_from_onset_envelope(vals, rate=100.0):
    """Tempo from an onset envelope via autocorrelation.

    Returns (bpm, phase_seconds) or (None, 0.0).  Lag range covers
    50-240 BPM; a mild preference for the 70-180 band avoids
    half/double-tempo picks, and slow songs stay slow because the
    long lag must actually correlate, not just exist."""
    vals = [max(0.0, _safe_float(v, 0.0) or 0.0) for v in vals]
    n = len(vals)
    if n < int(rate * 4):
        return None, 0.0
    mean = sum(vals) / n
    vals = [v - mean for v in vals]
    if sum(v * v for v in vals) <= 0:
        return None, 0.0
    lo = max(1, int(rate * 60.0 / 240.0))
    hi = min(n // 2, int(rate * 60.0 / 50.0))
    scores = {}
    for lag in range(lo, hi + 1):
        acc = 0.0
        for i in range(n - lag):
            acc += vals[i] * vals[i + lag]
        scores[lag] = acc / (n - lag)
    # Mild tempo prior centred on 120 BPM: dense music otherwise
    # locks onto subdivisions (KICK BACK read 240).  The prior is
    # weak enough that real 60/204 onsets still win (unit tests).
    def _weighted(lag):
        bpm_c = 60.0 * rate / lag
        return scores[lag] * math.exp(
            -0.55 * (math.log2(bpm_c / 120.0) ** 2))
    best_lag = max(scores, key=_weighted)
    # Octave-up correction: autocorrelation also peaks at 2x/3x
    # the true period (170/204 BPM read as 57/102).  If a divisor
    # lag correlates nearly as well, it is the real beat.  Slow
    # songs are safe: their divisor lag has no onsets to match.
    for _ in range(3):
        moved = False
        for div in (3, 2):
            cand = [l for l in range(round(best_lag / div) - 2,
                                      round(best_lag / div) + 3)
                    if l >= lo and l in scores]
            if cand:
                sub = max(cand, key=lambda l: scores[l])
                if scores[sub] >= 0.65 * scores[best_lag]:
                    best_lag = sub
                    moved = True
                    break
        if not moved:
            break
    if not best_lag:
        return None, 0.0
    bpm = round(60.0 * rate / best_lag, 1)
    # Phase: offset (mod period) with the strongest onsets.
    period = best_lag
    phase_best, phase_score = 0, None
    raw = [max(0.0, _safe_float(v, 0.0) or 0.0) for v in vals]
    for off in range(period):
        sc = sum(raw[i] for i in range(off, n, period))
        if phase_score is None or sc > phase_score:
            phase_best, phase_score = off, sc
    return bpm, round(phase_best / rate, 3)


def _onset_bpm(audio_file, total):
    """100Hz RMS onset envelope via ffmpeg astats, then autocorr."""
    try:
        p = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats",
             "-i", str(audio_file),
             "-af", "aresample=44100,astats=metadata=1:reset=441,"
                    "ametadata=print:key=lavfi.astats.Overall."
                    "RMS_level",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=600,
            encoding="utf-8", errors="replace")
        text = p.stderr or ""
        if p.returncode:
            _except_log(
                "onset_bpm_decode",
                RuntimeError(f"ffmpeg rc={p.returncode}"),
                once=True)
    except Exception as _exc:
        _except_log("onset_bpm_failed", _exc, once=True)
        return None, 0.0
    levels = []
    for line in text.splitlines():
        m = re.search(r"RMS_level=(-inf|nan|[-0-9.]+)", line)
        if m:
            levels.append(-90.0 if m.group(1) in ("-inf", "nan")
                          else (_safe_float(m.group(1), -90.0)
                                or -90.0))
    if len(levels) < 400:
        return None, 0.0
    # Onset = positive jump in level (dB), clipped.
    onset = [0.0]
    for i in range(1, len(levels)):
        onset.append(min(30.0, max(0.0, levels[i] - levels[i - 1])))
    return _bpm_from_onset_envelope(onset, rate=100.0)


def _estimate_bpm(energy):
    energy = _float_list(energy)
    if len(energy) < 8:
        return 120.0
    peaks = [i for i in range(1, len(energy) - 1)
             if energy[i] > energy[i - 1]
             and energy[i] > energy[i + 1]]
    if len(peaks) < 4:
        return 120.0
    gaps = [peaks[i + 1] - peaks[i]
            for i in range(len(peaks) - 1)]
    gaps = [g for g in gaps if g >= 1]
    if not gaps:
        return 120.0
    median = sorted(gaps)[len(gaps) // 2]
    bpm = 30.0 / max(0.1, median)
    if not math.isfinite(bpm) or bpm <= 0:
        return 120.0
    while bpm < 60:
        bpm *= 2
    while bpm > 180:
        bpm /= 2
    return round(bpm, 1)


def _bpm_from_beats(beats):
    beats = _float_list(beats, sort=True)
    if len(beats) < 2:
        return 120.0
    gaps = [beats[i + 1] - beats[i]
            for i in range(len(beats) - 1)]
    gaps = [g for g in gaps if g > 0.05]
    if not gaps:
        return 120.0
    median = sorted(gaps)[len(gaps) // 2]
    if median <= 0:
        return 120.0
    return round(_clamp(60.0 / median, 20.0, 400.0, 120.0), 1)


def _adapt_for_short_music(audio_file, cfg, progress):
    cfg = _sanitize_cfg(cfg)
    progress = _wrap_progress(progress)
    source_dur = max(0.0, _safe_float(
        _audio_duration(audio_file), 0.0))
    target_lo, target_hi = cfg["target_duration_seconds"]
    if source_dur >= target_lo:
        return cfg, {
            "adapted": False,
            "source_dur": round(source_dur, 2),
            "target": (target_lo, target_hi),
        }
    new_hi = max(0.5, round(source_dur, 1))
    # 極端に短い音楽で lo > hi にならないようにする
    new_lo = min(max(8.0, round(source_dur * 0.5, 1)), new_hi)
    post = cfg["post_kill_seconds"]
    min_pre = 2.0
    min_shot = min_pre + post
    if source_dur >= min_shot * 3:
        new_pre = min(cfg["pre_kill_seconds"],
                      round(source_dur / 3 - post, 2))
    else:
        new_pre = min(cfg["pre_kill_seconds"],
                      max(min_pre,
                          round(source_dur / 2 - post, 2)))
    new_pre = max(min_pre, new_pre)
    original_pre = cfg["pre_kill_seconds"]
    cfg = dict(cfg)
    cfg["pre_kill_seconds"] = round(new_pre, 2)
    cfg["target_duration_seconds"] = (new_lo, new_hi)
    info = {
        "adapted": True,
        "source_dur": round(source_dur, 2),
        "original_target": (target_lo, target_hi),
        "new_target": (new_lo, new_hi),
        "original_pre_kill": original_pre,
        "new_pre_kill": cfg["pre_kill_seconds"],
        "advice": (f"音楽が{source_dur:.1f}秒と短いため"
                   f"調整しました。{target_lo}秒以上の"
                   f"音楽を使用すると演出の幅が広がります"),
    }
    progress(
        f"  [ADAPT] 音楽 {source_dur:.1f}s < 目標 {target_lo}s のため、"
        f"pre_kill {original_pre}s→{cfg['pre_kill_seconds']}s、"
        f"target {target_lo}-{target_hi}s→{new_lo}-{new_hi}s に調整。")
    return cfg, info


def _critic_is_unrated(critic):
    """True when critic was enabled but produced zero shot evaluations."""
    if not isinstance(critic, dict):
        return False
    if not critic.get("enabled", True):
        return False
    try:
        evaluated = int(critic.get("evaluated", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        evaluated = 0
    err = str(critic.get("error", "") or "")
    # fix91: timeout abort keeps current output and completes.
    return evaluated <= 0 and err not in ("", "disabled", "timeout")


def _version_output_paths(out_mp4, versions):
    """Build ``<stem>_replayonly.mp4`` / ``<stem>_multiangle.mp4`` names.

    Existing files are never overwritten: on collision the base stem is
    auto-numbered (montage -> montage_2) like the UI did for montage.mp4.
    """
    p = Path(str(out_mp4))
    suffix = p.suffix or ".mp4"
    stem = p.stem or "montage"
    low = stem.lower()
    for tail in ("_replayonly", "_multiangle"):
        if low.endswith(tail):
            stem = stem[:-len(tail)] or "montage"
            break
    versions = [v for v in (versions or [])
                if isinstance(v, str) and v]
    if not versions:
        return {}

    def _targets(candidate):
        return {v: p.with_name(f"{candidate}_{v}{suffix}")
                for v in versions}

    candidate = stem
    if any(t.exists() for t in _targets(candidate).values()):
        m = re.search(r"_(\d+)$", stem)
        if m:
            base = stem[:m.start()] or "montage"
            n = int(m.group(1)) + 1
        else:
            base = stem
            n = 2
        while n < 10000:
            candidate = f"{base}_{n}"
            if not any(t.exists() for t in _targets(candidate).values()):
                break
            n += 1
    return {v: str(t) for v, t in _targets(candidate).items()}


def _log_critic_summary(version_tag, critic, cfg, progress):
    if not isinstance(critic, dict):
        return False
    tag = f"[{version_tag}] " if version_tag else ""
    model = critic.get("model") or cfg.get("vlm_model")
    progress(
        f"  {tag}[CRITIC] model={model}, "
        f"status={critic.get('status', '')}, "
        f"evaluated={critic.get('evaluated', 0)}, "
        f"boosted={critic.get('changed', 0)}, "
        f"rerender={bool(critic.get('rerender'))}, "
        f"error={critic.get('error', '')}")
    for _sid, _ev in (critic.get("evaluations") or {}).items():
        if not isinstance(_ev, dict):
            continue
        progress(
            f"  {tag}[CRITIC] {_sid}: vivid={_ev.get('vividness')}, "
            f"color={_ev.get('color_harmony')}, "
            f"motion={_ev.get('motion_energy')}, "
            f"avg={_ev.get('score_average')}, "
            f"decision={_ev.get('decision', '')}")
    if _critic_is_unrated(critic):
        progress(
            f"  {tag}[CRITIC] WARN 未評価 (evaluated=0) のため"
            f"完了扱いにしません: error={critic.get('error')} "
            f"reason={critic.get('reason', '')}")
        return True
    return False


_FILM_CACHE = {}


def _film_checkpoint_inputs(key):
    """fix210: determining inputs for a filmed-shot checkpoint.
    The film key already carries window/preset/killer/method
    version/AI camera values; header verification on reuse
    ensures a stale clip from different inputs is never used."""
    return {"film_key": [str(x) for x in key],
            "checkpoint_version": 210}


def _film_checkpoint_ok(clip_path, key):
    try:
        from .stabilize209 import cache_header_ok
        header_path = Path(str(clip_path) + ".checkpoint.json")
        if not Path(str(clip_path)).is_file() or \
                not header_path.is_file():
            return False
        header = json.loads(
            header_path.read_text(encoding="utf-8"))
        return cache_header_ok(
            header, _film_checkpoint_inputs(key))
    except Exception:
        return False


def _film_checkpoint_write(clip_path, key):
    try:
        from .stabilize209 import cache_key
        inputs = _film_checkpoint_inputs(key)
        Path(str(clip_path) + ".checkpoint.json").write_text(
            json.dumps({"key": cache_key(inputs),
                        "inputs": inputs},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
    except Exception as _exc:
        _except_log("film_checkpoint_write", _exc,
                    once=True)
def _capture_pass_patterns(shot):
    """fix125: AI capture_passes patterns, deduped.

    Audit: identical (preset, distance, pitch) patterns were
    filmed twice and sent to the critic as if different, and
    pattern[0] was never actually filmed (the base clip used
    the shot camera, then the winner label was overwritten
    with pattern[0]).  Returns valid unique patterns in AI
    order (max 3)."""
    out, seen = [], set()
    for pd in (shot.get("ai_capture_passes") or [])[:3]:
        if not isinstance(pd, dict):
            continue
        key = (pd.get("preset"), pd.get("distance_band"),
               pd.get("pitch_band"))
        if key in seen or not pd.get("preset"):
            continue
        seen.add(key)
        out.append(pd)
    return out


def _capture_pass_extra_budget(cfg=None):
    """fix125: optional safety cap on extra pass filmings.

    Default None = the AI's own allocation is the budget
    (1-3 patterns/shot, decided by the director).  Only an
    explicit cfg/env cap truncates, and it is logged."""
    raw = (cfg or {}).get("capture_pass_max_extra")
    if raw is None:
        raw = os.environ.get("MONTAGE_CAPTURE_PASS_MAX_EXTRA")
    val = _safe_float(raw)
    return None if val is None else max(0, int(val))


def filming_execution_problems237(shots):
    """fix237: shots filming cannot execute (ai_required).

    montage_59 attempt1 warn-accepted shot-002 without
    camera_track_target at the AI stage and hard-stopped
    mid-filming after 1223.7s.  The AI stage now re-asks
    such shots; this preflight is the last guard so any
    remaining hole fails named BEFORE any shot is filmed,
    never part-way through source_assign.
    """
    problems = []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        sid = shot.get("shot_id")
        if shot.get("ai_camera_track_target") not in (
                "protagonist", "victim", "midpoint"):
            problems.append(f"{sid}:camera_track_target")
        tf = shot.get("ai_target_focus")
        if not (isinstance(tf, dict)
                and isinstance(tf.get("killer"), (int, float))
                and isinstance(tf.get("victim"), (int, float))
                and max(0.0, float(tf["killer"]))
                + max(0.0, float(tf["victim"])) > 0):
            problems.append(f"{sid}:target_focus")
        if not shot.get("ai_target_focus_fallback"):
            problems.append(f"{sid}:target_focus_fallback")
        if not shot.get("ai_camera_preset"):
            problems.append(f"{sid}:camera_preset")
    return problems


def _film_3d_shots(vplan, version_name, target_path, progress,
                   cfg=None):
    """Film needed shots; set render_source/source_offset per shot.
    replayonly: all shots (failure raises, no recording fallback).
    multiangle: kill/skill/finale shots (failure keeps recording).
    fix122 (Aimin): after real filming, stop replay playback
    (finally; cache-only runs never touched playback)."""
    _state = {"actually_filmed": False}
    try:
        # fix236: HUD/nearClip applied once for the whole
        # filming loop (verified per shot, restored at
        # session end) instead of per shot.
        from .replay_film import film_session as _fs236
        with _fs236(progress):
            return _film_3d_shots_impl(
                vplan, version_name, target_path, progress,
                _state, cfg=cfg)
    finally:
        if _state["actually_filmed"]:
            try:
                from .replay_film import _http
                _http("POST", "/replay/playback",
                      {"paused": True}, timeout=3.0)
                progress("  [FILM] 撮影後リプレイ再生を停止")
            except Exception as _exc:
                progress(f"  [FILM] 再生停止失敗（続行）: {_exc}")


def _film_3d_shots_impl(vplan, version_name, target_path,
                        progress, _state, cfg=None):
    from .replay_film import film_shot
    shots = vplan.get("shots") or []
    out_dir = Path(str(target_path)).parent / ".montage_film_cache"
    # fix125: capture-pass budget plan + timings visibility.
    # Planned = AI allocation; executed = after dedupe/cap.
    _need_idx = [i for i, sh in enumerate(shots)
                 if isinstance(sh, dict) and (
                     version_name == "replayonly"
                     or _multiangle_use_replay(shots, i))]
    _patterns = {i: _capture_pass_patterns(shots[i])
                 for i in _need_idx}
    _planned = sum(len(shots[i].get("ai_capture_passes") or [])
                   for i in _need_idx)
    _extra_budget = _capture_pass_extra_budget(cfg)
    _allow = {i: len(_patterns[i]) for i in _need_idx}
    if _extra_budget is not None:
        # fix210: executed pass count = AI plan count.  A
        # resource cap that would cut/reprioritize AI passes
        # is a named error (replan), never a silent cut.
        _needed_extra = sum(
            max(0, len(_patterns[i]) - 1) for i in _need_idx)
        if _needed_extra > _extra_budget:
            raise RuntimeError(
                "capture_pass_budget_exceeded: AI計画の追加"
                f"撮影パス{_needed_extra}件が上限"
                f"{_extra_budget}件を超えるため、プログラムで"
                "削らず中止しました（AI再計画が必要）")
    _executed_plan = sum(min(len(_patterns[i]), _allow[i])
                         for i in _need_idx)
    _film_timings = {
        "capture_passes_planned": _planned,
        "capture_passes_executed": 0,
        "capture_pass_extra_budget": _extra_budget,
        "film_base_s": 0.0, "capture_pass_film_s": 0.0,
        "capture_pass_critic_s": 0.0, "winners": {}}
    vplan["film_timings"] = _film_timings
    progress(
        f"  [FILM] capture_passes planned={_planned} "
        f"unique={sum(len(v) for v in _patterns.values())} "
        f"executed_plan={_executed_plan} "
        f"extra_budget={_extra_budget}")
    # fix206: warm up + pre-sample/cache all trajectories before
    # filming; one-side failures surface here with counts instead
    # of aborting mid-filming.  Disabled by MONTAGE_TRAJ_PREFLIGHT=0.
    # fix210: any preflight failure stops BEFORE filming
    # (no log-and-continue); result persisted next to the
    # film cache.  MONTAGE_TRAJ_PREFLIGHT=0 is the explicit
    # opt-out (preflight_trajectories returns None then).
    from .replay_film import preflight_trajectories as _traj_pre
    _pre = _traj_pre(
        [shots[i] for i in _need_idx], progress=progress,
        replay_id=str((cfg or {}).get("replay_id") or ""))
    if _pre is not None:
        progress(f"  [TRAJ-PREFLIGHT] summary ok={len(_pre['ok'])} "
                 f"failed={len(_pre['failed'])} {_pre['failed']}")
        vplan["traj_preflight"] = {
            "ok": [str(x) for x in _pre["ok"]],
            "failed": [[str(a), str(b), str(c)]
                       for a, b, c in _pre["failed"]]}
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "preflight_result.json").write_text(
                json.dumps(vplan["traj_preflight"],
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError as _pre_io:
            progress(f"  [TRAJ-PREFLIGHT] persist failed "
                     f"({_pre_io})")
        if _pre["failed"]:
            raise RuntimeError(
                "trajectory_preflight_failed: 撮影前に軌道"
                f"取得失敗{len(_pre['failed'])}件 "
                f"{_pre['failed']} のため撮影を開始しません"
                "（fix210）")
    filmed = 0
    # fix141 filming/render pipeline: as each shot finishes
    # filming, its round-1 render starts on a side executor
    # while the next shot films.  replayonly only (multiangle
    # source assignment can still change the source).
    # MONTAGE_PIPELINE=0 disables; render_final_mp4 reuses
    # only on exact hash+source match, else normal path.
    # fix156: breaker reset is per generation
    # (one_click_pipeline), so a tripped breaker also
    # covers the second version's shots.
    _pipe_ex = None
    _pipe_futures = {}
    _pipe_gate = None
    # fix210: GenerationFence wired into filming retries +
    # parallel prerender results (stale failures fenced out).
    try:
        from .stabilize209 import GenerationFence as _GF210
        _fence210 = _GF210()
    except Exception as _exc:
        _except_log("generation_fence_import", _exc,
                    progress, once=True)
        _fence210 = None
    vplan["_generation_fence"] = _fence210
    if version_name == "replayonly" and \
            os.environ.get("MONTAGE_PIPELINE") != "0":
        # fix156: 4 workers, gate keeps 2 concurrent while
        # filming (fix150 filming timeout), opened after
        # filming so the backlog drains with 4 (montage_34
        # round-1 wait 648s on 2 workers, 4-worker pool idle).
        _drain = max(1, min(4, int(_sanitize_cfg(
            cfg or {})["parallel_workers"])))
        _pipe_gate = _PrerenderGate(
            filming_workers=min(2, _drain),
            drain_workers=_drain)
        _pipe_ex = ThreadPoolExecutor(max_workers=_drain)
        vplan["_prerender_executor"] = _pipe_ex
        vplan["_prerender_futures"] = _pipe_futures
        vplan["_prerender_gate"] = _pipe_gate
    # fix150: filming retry with the SAME AI direction.  A
    # filming timeout (m33 shot-004: longest segment 7.39s,
    # lossless VP9 filming slowed by 2 parallel prerenders)
    # must not kill the whole run.  Between attempts, drain
    # the prerender pipeline so the retry films without CPU
    # competition, and reset replay state (stop recording,
    # clear sequence, pause).  Shot exclusion is NOT done
    # silently: after 3 attempts the error propagates.
    def _film_with_retry(_shot, _out):
        from .replay_film import ReplayFilmError, _http as _rf_http
        _last_exc = None
        for _attempt in range(1, 4):
            try:
                _res = film_shot(_shot, _out, progress)
                if _fence210 is not None:
                    _fence210.record(
                        str(_shot.get("shot_id")), _attempt,
                        True, "filmed")
                return _res
            except ReplayFilmError as _exc:
                if _fence210 is not None:
                    _accepted = _fence210.record(
                        str(_shot.get("shot_id")), _attempt,
                        False, str(_exc)[:120])
                    if not _accepted:
                        progress(
                            f"  [FENCE] {_shot.get('shot_id')} "
                            f"stale failure gen={_attempt} "
                            "fenced out")
                _last_exc = _exc
                progress(
                    f"  [FILM-RETRY] {_shot.get('shot_id')} "
                    f"attempt={_attempt}/3 failed: {_exc}")
                if _attempt >= 3:
                    break
                if _pipe_futures:
                    progress(
                        "  [FILM-RETRY] 並行render完了を待って"
                        "から再撮影します")
                    for _fut, _h, _c in list(
                            _pipe_futures.values()):
                        try:
                            _fut.result(timeout=600)
                        except Exception as _drain_exc:
                            # prerender failure/timeout must
                            # not vanish: retry may film
                            # against live prerender work
                            _except_log(
                                "film_retry_prerender_drain",
                                _drain_exc, progress)
                # fresh wav next attempt: delete failed take
                try:
                    Path(str(_out).replace(
                        ".webm", "_game.wav")).unlink(
                        missing_ok=True)
                except Exception as _wav_exc:
                    _except_log(
                        "film_retry_stale_wav_unlink",
                        _wav_exc, progress)
                from .replay_film import is_api_alive as _alive
                progress(
                    f"  [FILM-RETRY] api_alive={_alive()} "
                    f"next_attempt={_attempt + 1}")
                for _path, _payload in (
                        ("/replay/recording",
                         {"recording": False}),
                        ("/replay/sequence", {}),
                        ("/replay/playback",
                         {"paused": True, "speed": 1.0})):
                    try:
                        _rf_http("POST", _path, _payload,
                                 timeout=2.0)
                    except Exception as _reset_exc:
                        _except_log(
                            "film_retry_replay_reset"
                            f"{_path}", _reset_exc, progress)
                time.sleep(2.0)
        raise _last_exc
    for _i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        need = version_name == "replayonly" or \
            _multiangle_use_replay(shots, _i)
        if not need:
            continue
        # fix97: cache key carries the protagonist + filming method
        # version, so a protagonist change (or the pre-tracking
        # static-camera takes) can never be silently reused.
        _killer = next((str(e.get("killer") or "")
                        for e in (shot.get("events") or [])
                        if isinstance(e, dict) and e.get("killer")), "")
        key = (round(float(shot.get("start") or 0), 3), round(float(shot.get("end") or 0), 3),
               str((shot.get("camera") or {}).get("preset") or ""),
               _killer, "fix161-hp-only-pid-audio",
               shot.get("ai_camera_yaw_offset_deg"),
               shot.get("ai_camera_base_yaw_deg"),
               shot.get("ai_camera_pitch_deg"),
               shot.get("ai_camera_distance_mult"),
               shot.get("ai_camera_track_target"))
        _passes = _patterns.get(_i, [])[:_allow.get(_i, 0)]
        shot["ai_capture_pass_planned"] = len(
            shot.get("ai_capture_passes") or [])
        shot["ai_capture_pass_executed"] = len(_passes)
        if len(_passes) >= 2:
            # fix116/125: every AI pattern (incl. [0]) is
            # filmed with its own preset/bands; the critic
            # AI picks the winner, losers are deleted.  The
            # program never picks a pattern itself.
            _band_dist = {"close": 0.88, "mid": 1.10,
                          "far": 1.27}
            _band_pitch = {"low": 30.0, "mid": 42.0,
                           "high": 57.0}
            _pass_clips = []
            _t_pass = time.monotonic()
            for _pi, _pd in enumerate(_passes):
                _pshot = copy.deepcopy(shot)
                _pshot.pop("_kill_context_cache", None)
                if isinstance(shot.get("_kill_context_cache"),
                              dict):
                    _pshot["_kill_context_cache"] = \
                        shot["_kill_context_cache"]
                _pshot["ai_camera_preset"] = _pd.get("preset")
                _pshot["ai_viewpoint_sequence"] = [
                    _pd.get("preset")]
                _pshot["ai_camera_mode"] = "preset"
                if _pd.get("distance_band") not in _band_dist \
                        or _pd.get("pitch_band") not in _band_pitch:
                    raise RuntimeError(
                        f"{shot.get('shot_id')}: capture pass "
                        f"band不正 {_pd}（AI必須、既定値で"
                        "補完しません fix210）")
                _pshot["ai_camera_distance_mult"] = \
                    _band_dist[_pd["distance_band"]]
                _pshot["ai_camera_pitch_deg"] = \
                    _band_pitch[_pd["pitch_band"]]
                _pshot["camera"] = {}
                solve_camera_for_shots(
                    {"shots": [_pshot]},
                    {"ai_required": True})
                _pkey = key + (_pd.get("preset"),
                               _pd.get("distance_band"),
                               _pd.get("pitch_band"), "pass")
                _tag = re.sub(
                    r"[^A-Za-z0-9_-]", "_",
                    f"{_pd.get('preset')}_"
                    f"{_pd.get('distance_band')}_"
                    f"{_pd.get('pitch_band')}")
                _pout = (out_dir
                         / f"{shot.get('shot_id','shot')}"
                         f"_{key[0]:.0f}_pass{_pi}_{_tag}.webm")
                _pclip = _FILM_CACHE.get(_pkey)
                if (not _pclip or not Path(_pclip).is_file()) \
                        and _film_checkpoint_ok(_pout, _pkey):
                    _pclip = str(_pout)
                    _FILM_CACHE[_pkey] = _pclip
                    progress(
                        f"  [FILM] {shot.get('shot_id')} pass"
                        f"{_pi} checkpoint再利用")
                if not _pclip or not Path(_pclip).is_file():
                    _state["actually_filmed"] = True
                    _pclip = _film_with_retry(_pshot, _pout)
                    _FILM_CACHE[_pkey] = _pclip
                    _film_checkpoint_write(_pclip, _pkey)
                _pass_clips.append((_pd, _pclip))
            _film_timings["capture_pass_film_s"] = round(
                _film_timings["capture_pass_film_s"]
                + time.monotonic() - _t_pass, 2)
            _film_timings["capture_passes_executed"] += \
                len(_pass_clips)
            from . import video_critic as _vc
            _critic_cfg = dict(cfg or {})
            _critic_cfg.setdefault("ffmpeg", FFMPEG)
            _t_critic = time.monotonic()
            _winner = _vc.select_capture_pass(
                shot, _pass_clips, _critic_cfg, progress)
            _film_timings["capture_pass_critic_s"] = round(
                _film_timings["capture_pass_critic_s"]
                + time.monotonic() - _t_critic, 2)
            if _winner is None:
                raise RuntimeError(
                    f"{shot.get('shot_id')}: capture pass"
                    "採用をcritic AIが決められなかったため"
                    "停止（プログラムでは選ばない）")
            shot["ai_capture_pass_winner"] = _winner
            _film_timings["winners"][
                str(shot.get("shot_id"))] = _winner
            _wpd, clip = _pass_clips[_winner]
            if isinstance(_wpd, dict):
                shot["ai_camera_preset"] = _wpd.get("preset")
                shot["ai_distance_band"] = \
                    _wpd.get("distance_band")
                shot["ai_pitch_band"] = \
                    _wpd.get("pitch_band")
            for _li, (_lpd, _lclip) in enumerate(_pass_clips):
                if _li != _winner:
                    try:
                        Path(_lclip).unlink(missing_ok=True)
                    except OSError:
                        pass
                    for _ck in [k for k, v in
                                _FILM_CACHE.items()
                                if v == _lclip]:
                        _FILM_CACHE.pop(_ck, None)
            progress(
                f"  [FILM] {shot.get('shot_id')} capture "
                f"passes={len(_pass_clips)} "
                f"winner={_winner}")
        else:
            _t_base = time.monotonic()
            _out_clip = (out_dir
                         / f"{shot.get('shot_id','shot')}"
                         f"_{key[0]:.0f}_fix105.webm")
            clip = _FILM_CACHE.get(key)
            if (not clip or not Path(clip).is_file()) \
                    and _film_checkpoint_ok(_out_clip, key):
                clip = str(_out_clip)
                _FILM_CACHE[key] = clip
                progress(
                    f"  [FILM] {shot.get('shot_id')} "
                    "checkpoint再利用")
            if not clip or not Path(clip).is_file():
                _state["actually_filmed"] = True
                clip = _film_with_retry(shot, _out_clip)
                _FILM_CACHE[key] = clip
                _film_checkpoint_write(clip, key)
            else:
                progress(f"  [FILM] {shot.get('shot_id')} キャッシュ再利用")
            _film_timings["film_base_s"] = round(
                _film_timings["film_base_s"]
                + time.monotonic() - _t_base, 2)
            _film_timings["capture_passes_executed"] += \
                len(_passes)
        shot["render_source"] = clip
        shot["source_kind"] = "3d"
        shot["source_offset"] = float(shot.get("start") or 0.0)
        shot["filmed_3d"] = True
        filmed += 1
        # fix164: effect-peak detection + AI judgment on the
        # raw filmed clip, before prerender starts, so the
        # prerender hash already carries the AI's choice.
        # Vision model stays resident across shots; the
        # critic stage unloads it later as before.
        _judge_effect_peak(
            shot, clip, cfg, vplan.get("music") or {},
            progress, keep_alive=-1)
        if _pipe_ex is not None:
            try:
                _pcfg = _sanitize_cfg(cfg or {})
                # fix236: prerender must render with the
                # same base grade render_final_mp4 applies,
                # else reuse is correctly refused every time.
                _pcfg, _ = _apply_base_grade_cfg(
                    _pcfg, vplan)
                _pbp = _beat_params(
                    (vplan.get("music") or {}).get("beats")
                    or [], 0.5)
                if _pbp["period"]:
                    _pcfg["_beat_period"] = _pbp["period"]
                    _pcfg["_beat_first"] = _pbp["first"]
                _pinfo = _probe_video_info(clip) or {}
                # fix202: unique prerender dir per process/run;
                # shared .prerender/shot-NNN.mp4 names let a
                # stale/concurrent write corrupt the file xfade
                # later opened (montage_48 invalid data).
                _pdir = (out_dir / ".prerender" /
                         f"run-{os.getpid()}-"
                         f"{int(time.monotonic() * 1000)}")
                _pdir.mkdir(parents=True, exist_ok=True)
                _pipe_futures[_i] = (
                    _pipe_ex.submit(
                        _pipe_gate.run,
                        _render_one_shot_worker,
                        copy.deepcopy(shot), _i, clip, _pcfg,
                        _pdir, _pcfg["fps"],
                        _safe_float(_pinfo.get("duration"),
                                    60.0),
                        bool(_pinfo.get("audio"))),
                        _shot_render_fingerprint(shot, _pcfg),
                        str(clip))
                progress(
                    f"  [PIPELINE] {shot.get('shot_id')} "
                    "render開始（撮影と並行）")
            except Exception as _pex:
                progress(
                    f"  [PIPELINE] 開始失敗（通常render）: "
                    f"{_pex}")
    if _pipe_gate is not None and _pipe_gate.open():
        progress("  [PIPELINE] 撮影完了: prerender gate "
                 "2->4 workers (backlog drain)")
    if version_name == "replayonly" and filmed == 0:
        raise RuntimeError("3D撮影できたショットがありません")
    progress(f"  [FILM] {version_name}: {filmed} shots filmed "
             f"film_timings={_film_timings}")
    # fix145: aggregate LoL PID game-audio diag for the mix log
    _ga_diags = [sh.get("game_audio") for sh in shots
                 if isinstance(sh, dict)
                 and isinstance(sh.get("game_audio"), dict)]
    if _ga_diags:
        _ga_ok = [d for d in _ga_diags
                  if d.get("mode") == "process_loopback"]
        vplan["game_audio"] = dict(
            _ga_ok[0] if _ga_ok else _ga_diags[0],
            shots_with_audio=len(_ga_ok),
            shots_total=len(_ga_diags))
        progress(f"  [GAME_AUDIO] filming diag="
                 f"{vplan['game_audio']}")
        # fix172: anchor success rate + per-shot measured
        # offset report (montage_40 muted 2/8 anchorless).
        _ga_anchor_ok = [d for d in _ga_diags
                         if not d.get("anchor_missing")]
        _ga_extrap = [d for d in _ga_diags
                      if d.get("anchor_extrapolated_start_s")
                      or d.get("anchor_extrapolated_end_s")]
        progress(
            "  [GAME_AUDIO_ANCHOR] "
            f"success={len(_ga_anchor_ok)}/{len(_ga_diags)} "
            f"extrapolated={len(_ga_extrap)} "
            f"muted={len(_ga_diags) - len(_ga_anchor_ok)} "
            "offsets_ms="
            f"{[d.get('audio_sync_offset_ms') for d in _ga_diags]}")
    return filmed


# --- fix100: AI direction record JSON (Aimin 2026-12-16:
# "作成したら、した演出の.jsonファイルを作成する").
# After generation, save what the AI actually directed (music
# segment, kill order, per-shot camera/effects/colour/ramps/
# skillshot emphasis, critic scores) next to the outputs so the
# direction can be inspected/reused instead of only scrolling logs.
_DIRECTION_SHOT_FIELDS = (
    "shot_id", "anchor_time", "start", "end", "output_start",
    "output_end", "is_finale", "skillshot", "multi_kill",
    "source_kind", "filmed_3d",
    # fix164 effect-peak candidates + AI choice + QA
    "effect_peak",
    # fix172 per-shot game-audio anchor diag
    "game_audio",
    # fix130 composition execution record
    "shot_group_id", "group_kill_positions",
    "group_emphasis_positions", "group_kill_times",
    "group_emphasis_kill_times", "group_member_shot_ids",
    "group_merge", "group_internal_boundary")

def build_direction_record(plan, master, segment, outputs,
                           version_results, cfg, audio_file=None):
    plan = plan if isinstance(plan, dict) else {}
    shots = []
    for shot in plan.get("shots") or []:
        if not isinstance(shot, dict):
            continue
        row = {k: shot.get(k) for k in _DIRECTION_SHOT_FIELDS
               if shot.get(k) is not None}
        # every AI-directed field, verbatim (ai_camera_*, ai_lut,
        # ai_punch, speed ramps, skillshot emphasis, ...)
        row["ai_direction"] = {
            k: v for k, v in shot.items() if k.startswith("ai_")}
        cam = shot.get("camera")
        if isinstance(cam, dict) and cam.get("preset"):
            row["camera_preset"] = cam.get("preset")
        row["events"] = [
            {k: e.get(k) for k in
             ("time", "killer", "victim", "skillshot", "multi_kill")
             if e.get(k) is not None}
            for e in (shot.get("events") or [])
            if isinstance(e, dict)]
        shots.append(row)
    ai_master = plan.get("ai_master") if isinstance(
        plan.get("ai_master"), dict) else None
    _ai_director_info = (plan.get("ai_director")
                         if isinstance(plan.get("ai_director"), dict)
                         else {})
    _ai_model = (_ai_director_info.get("model")
                 or (ai_master or {}).get("model")
                 or _configured_ai_model())
    _critic_info = (plan.get("critic")
                    if isinstance(plan.get("critic"), dict) else {})
    _critic_model = _critic_info.get("model")
    for _vr in (version_results or {}).values():
        if not isinstance(_vr, dict):
            continue
        _critic_model = _critic_model or _vr.get("critic_model")
        if not _critic_model and isinstance(_vr.get("critic"), dict):
            _critic_model = _vr["critic"].get("model")
    _critic_model = (_critic_model
                     or (cfg or {}).get("vlm_model")
                     or DEFAULT_CONFIG["vlm_model"])
    return {
        "schema": "AI_DIRECTION_V1",
        "説明": "AIが決めた演出の記録。音楽解析の解釈・音楽区間・"
                "キル順・音ハメ編集計画（カット長/ビート/遷移）・"
                "出力構成・ショットごとのカメラ/エフェクト/色味/"
                "スロー加速/スキルショット強調と、critic評価。",
        "directed_by": ("ai_master" if ai_master else
                        "ai_director" if isinstance(
                            plan.get("ai_director"), dict)
                        and plan["ai_director"].get("enabled")
                        else "rule_fallback"),
        "ai_model": _ai_model,
        "critic_model": _critic_model,
        "critic": plan.get("critic"),
        "protagonist": (cfg or {}).get("target_player"),
        "protagonist_champion": (cfg or {}).get(
            "protagonist_champion"),
        "music_file": str(audio_file) if audio_file else None,
        "music_segment": segment,
        "ai_master": ai_master,
        # fix101: AI music interpretation / edit / output plan
        "music_interpretation": (ai_master or {}).get(
            "music_interpretation"),
        "music_analysis_summary": (ai_master or {}).get(
            "music_analysis_summary"),
        # fix217: post-shift music verification record
        "music_peak_verification": (ai_master or {}).get(
            "music_peak_verification"),
        "music_segment_shifts": (ai_master or {}).get(
            "music_segment_shifts"),
        "edit_plan": (ai_master or {}).get("edit_plan"),
        "output_plan": (ai_master or {}).get("output_plan"),
        "master_reason": (master or {}).get("reason")
                         if isinstance(master, dict) else None,
        "mood": (master or {}).get("mood")
                if isinstance(master, dict) else None,
        "shots": shots,
        # fix169 beat-sync measurement (kill/peak vs beat)
        "beat_sync_report": plan.get("beat_sync_report"),
        "outputs": {k: str(v) for k, v in (outputs or {}).items()},
        "versions": {
            k: {"output": str(v.get("output")),
                "ai_model": v.get("ai_model"),
                "critic_model": v.get("critic_model"),
                "critic": v.get("critic"),
                "timings": v.get("timings"),
                "ai_director": v.get("ai_director")}
            for k, v in (version_results or {}).items()
            if isinstance(v, dict)},
    }

def direction_json_path(outputs):
    """<output stem>_direction.json in the output folder.

    montage_5_replayonly.mp4 + montage_5_multiangle.mp4 share
    montage_5_direction.json; single output keeps its stem."""
    first = next(iter((outputs or {}).values()), None)
    if not first:
        return None
    p = Path(str(first))
    stem = p.stem
    for suffix in ("_replayonly", "_multiangle"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return p.parent / f"{stem}_direction.json"

def write_direction_json(record, outputs, progress=print):
    path = direction_json_path(outputs)
    if path is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2,
                       default=str),
            encoding="utf-8")
    except Exception as exc:
        progress(f"  [WARN] 演出JSONを保存できませんでした: {exc}")
        return None
    progress(f"  [DIRECTION] AI演出JSONを保存: {path}")
    return str(path)


def _one_click_pipeline_impl(replay_path=None, recording_path=None,
                       recording_dir=None,
                       audio_file=None, out_mp4=None,
                       config=None, progress=None,
                       on_plan=None):
    cfg = _sanitize_cfg(config)
    progress = _wrap_progress(progress)
    # fix210: production entry fixes ai_required=True.  Only an
    # explicit allow_non_ai_test=True (tests) may run rule-based.
    if not (isinstance(config, dict)
            and config.get("allow_non_ai_test") is True):
        if not cfg.get("ai_required"):
            progress("  [AI] ai_required forced True "
                     "(production; fix210)")
        cfg["ai_required"] = True
    # fix156: one generation = one GPU crash-breaker run
    # (both versions + prerenders + critic rounds).
    _reset_gpu_shot_circuit()
    # fix91: recording is chosen as a folder. recording_dir (or
    # config["recording_dir"]) is the folder; the existing folder
    # handling below reads the whole DOR folder (JSON+clips+full).
    if not recording_path:
        recording_path = recording_dir or cfg.get("recording_dir")

    def _is_file(p):
        if not p or not isinstance(p, (str, os.PathLike)):
            return False
        try:
            return Path(p).is_file()
        except (OSError, ValueError):
            return False

    def _is_dir(p):
        if not p or not isinstance(p, (str, os.PathLike)):
            return False
        try:
            return Path(p).is_dir()
        except (OSError, ValueError):
            return False

    if not _is_file(audio_file):
        raise FileNotFoundError(
            f"Music file not found: {audio_file}")
    audio_file = str(audio_file)
    replayonly = bool(cfg.get("replayonly_mode"))
    # Recording input: a folder or an mp4 inside a folder both read the
    # whole DOR folder (JSON + clips + full recording).  A folder input is
    # resolved to its full recording so downstream rendering has a real
    # video path; the folder metadata is still re-read in apply_kill_mapping.
    rec_ok = False
    rec_video = None
    rec_resolve_reason = ""
    if recording_path:
        if _is_dir(recording_path):
            try:
                _resolved, _ctx = _killscene.resolve_recording_input(
                    str(recording_path))
            except Exception as _exc:
                _resolved, _ctx = None, None
                rec_resolve_reason = (
                    f"DORフォルダーの読み込みに失敗: "
                    f"{type(_exc).__name__}: {_exc}")
            if _resolved and _is_file(_resolved) \
                    and _looks_like_video(_resolved):
                rec_ok = True
                rec_video = str(_resolved)
                _ctx = _ctx if isinstance(_ctx, dict) else {}
                progress(
                    f"  [DOR] フォルダー全体を読み込み: {recording_path} "
                    f"-> フル録画 {Path(rec_video).name} "
                    f"(kind={_ctx.get('kind')}, "
                    f"clips={len(_ctx.get('clips') or {})}, "
                    f"events={len(_ctx.get('events') or [])})")
            else:
                # fix105: say what IS in the folder (montage_7 folder
                # held only ClipEvents.json/TotalEvents.json/cover.png
                # -- dor.gg had not recorded any mp4 there).
                try:
                    _names = sorted(
                        q.name for q in Path(
                            str(recording_path)).iterdir())[:8]
                except OSError:
                    _names = []
                rec_resolve_reason = (
                    "録画フォルダーにmp4等の動画がありません: "
                    f"{recording_path} (中身: "
                    f"{', '.join(_names) if _names else '空'})。"
                    "mp4が入っているDORフォルダーを選んでください")
                progress(f"  [WARN] {rec_resolve_reason}")
        elif _is_file(recording_path) and _looks_like_video(recording_path):
            rec_ok = True
            rec_video = str(recording_path)
    rep_ok = _is_file(replay_path) and _looks_like_video(replay_path)
    # fix92: .rofl / replay folder is filmable via Replay API (main-app
    # sequence+game-recording route), not events-only anymore.
    rofl_path = None
    film_ok = False
    if not rep_ok and cfg.get("replay_film", True):
        try:
            from .replay_film import resolve_rofl, is_api_alive
            rofl_path = resolve_rofl(replay_path, progress)
            if rofl_path:
                film_ok = is_api_alive()
                if film_ok:
                    progress(f"  [FILM] Replay API撮影で3D版を作成: {Path(rofl_path).name}")
                else:
                    progress("  [WARN] [FILM] Replay API未起動のため3D撮影不可。LoLでリプレイを開いてから生成してください")
        except Exception as _exc:
            progress(f"  [WARN] [FILM] 撮影可否確認失敗: {_exc}")
    rep_film_ok = bool(rofl_path and film_ok)
    if isinstance(replay_path, (str, os.PathLike)):
        replay_path = str(replay_path)
    else:
        replay_path = None
    if replayonly:
        # Pure 3D-replay mode: a recording is never used, and a .rofl is
        # events-only (not a renderable replay video).
        if not rep_ok and not rep_film_ok:
            raise ValueError(
                "replayonly は3Dリプレイ映像のみ使用できます。録画は使用しません。"
                "LoLでリプレイを開いた状態で .rofl / リプレイフォルダーを指定するか、"
                "3Dリプレイ動画(.mp4等)を指定してください。")
        source_video = str(replay_path) if rep_ok else str(rofl_path)
    elif rec_ok:
        source_video = str(rec_video)
    elif rep_ok:
        source_video = str(replay_path)
    elif _is_file(recording_path):
        source_video = str(recording_path)
    elif _is_file(replay_path):
        source_video = str(replay_path)
    else:
        raise FileNotFoundError(
            "Neither a recording video nor a replay video exists "
            "(.rofl is events-only)")
    # Which versions can be produced from the available materials?
    legacy_single = (not rec_ok and not rep_ok and not rep_film_ok)
    versions = []
    skipped_versions = {}
    if not legacy_single:
        if replayonly:
            versions = ["replayonly"]
            skipped_versions["multiangle"] = (
                "replayonly_mode=True のため multiangle 版は生成しません")
        else:
            if rep_ok or rep_film_ok:
                versions.append("replayonly")
            elif rofl_path:
                skipped_versions["replayonly"] = (
                    "Replay APIが起動していないためリプレイだけ版は作成できません。"
                    "LoLでリプレイを開いてから生成してください")
            else:
                skipped_versions["replayonly"] = (
                    ".rofl / リプレイフォルダー / 3Dリプレイ動画が指定されていないため、"
                    "リプレイだけ版は作成できません")
            if rec_ok:
                versions.append("multiangle")
            else:
                _why = rec_resolve_reason or (
                    "録画素材 (mp4 または DOR フォルダー) が"
                    "指定されていない")
                skipped_versions["multiangle"] = (
                    f"録画素材がないため録画＆リプレイ版は作成できません: "
                    f"{_why}")
    if not out_mp4 or not isinstance(out_mp4, (str, os.PathLike)):
        out_mp4 = str(Path.cwd() / "montage.mp4")
        progress(f"  [WARN] 出力先未指定のため {out_mp4} に保存")
    out_mp4 = str(out_mp4)
    version_paths = (_version_output_paths(out_mp4, versions)
                     if versions else {})
    for _vreason in skipped_versions.values():
        progress(f"  [WARN] [twoview] {_vreason}")
    if versions:
        progress(
            "  [TWOVIEW] 生成版: "
            + ", ".join(f"{v}={version_paths.get(v)}" for v in versions))
    if not shutil.which(FFMPEG):
        progress(
            "  [WARN] ffmpeg が PATH に見つかりません。"
            "レンダリングに失敗する可能性があります")
    timings = {}
    t0 = time.monotonic()
    # fix219: counted stage progress visible from outside
    # (<out>.progress.json/.log, 5s heartbeat, attempt).
    from .progress219 import StageProgress as _SP219
    _prog219 = _SP219(
        out_mp4,
        attempt=cfg.get("attempt")
        or os.environ.get("MONTAGE_ATTEMPT") or 1)
    _prog219.heartbeat_start()
    # fix221: the wrapper below reads this to record
    # finish("failed") on any exception (was: status stayed
    # "running" forever, review progress219-1).
    globals()["_ACTIVE_PROGRESS221"] = _prog219
    _orig_progress219 = progress
    def progress(msg, _o=_orig_progress219, _p=_prog219):
        _p.message(msg)
        if _p.hard_budget_s and \
                time.monotonic() - _p.t0 > _p.hard_budget_s:
            raise TimeoutError(
                f"全体ハード予算超過 "
                f"{time.monotonic() - _p.t0:.0f}s>"
                f"{_p.hard_budget_s:.0f}s stage={_p.stage} "
                f"waiting={_p.waiting_for} "
                "(MONTAGE_HARD_BUDGET_S)")
        _o(msg)
    _prog219.start("adapt")
    progress(f"  [PROGRESS219] stage=adapt 0/9 (0.0%) "
             f"file={_prog219.json_path} log={_prog219.log_path}")
    progress("Checking music duration...")
    cfg, adapt_info = _adapt_for_short_music(
        audio_file, cfg, progress)
    timings["adapt"] = round(time.monotonic() - t0, 2)
    _prog219.done("adapt"); _prog219.start("parallel_prep")
    # fix218 speed: music analysis (audio file), replay
    # event extraction (replay file) and reference-library
    # check are independent inputs; run them in parallel
    # instead of serially.  No Ollama model is involved,
    # no quality change, results identical.  Progress
    # callbacks already run from worker threads elsewhere
    # (shot render / LUT audit).
    _t_par218 = time.monotonic()
    _par218 = {}
    def _music218():
        _t = time.monotonic()
        _r = analyze_music(audio_file)
        _par218["music_s"] = round(
            time.monotonic() - _t, 2)
        return _r
    def _refs218():
        _t = time.monotonic()
        try:
            from . import janetto_refs as _jr218
            _r = _jr218.ensure_library(progress)
            _par218["refs_s"] = round(
                time.monotonic() - _t, 2)
            return _r, None
        except Exception as _exc218:
            _par218["refs_s"] = round(
                time.monotonic() - _t, 2)
            return None, _exc218
    _replay_diag218 = {}
    _scan_last_pct = [-1.0]
    def _ev_log218(msg):
        text = "" if msg is None else str(msg)
        if text.strip():
            progress("  " + text)
    def _ev_progress218(pct, cur, length, kill_count):
        _p = _safe_float(pct)
        if _p is None:
            return
        if _p >= 100.0 or _p - _scan_last_pct[0] >= 10.0:
            _scan_last_pct[0] = _p
            progress(
                f"  replay scan: {_p:.0f}% "
                f"({_safe_float(cur, 0.0):.0f}/"
                f"{_safe_float(length, 0.0):.0f}s, "
                f"kills={_safe_int(kill_count, 0)})")
    def _replay218():
        _t = time.monotonic()
        try:
            _ev = extract_replay_events(
                replay_path,
                diagnostics=_replay_diag218,
                progress=_ev_progress218, log=_ev_log218)
            _err = None
        except Exception as _exc218:
            _ev, _err = [], _exc218
        _par218["replay_s"] = round(
            time.monotonic() - _t, 2)
        return _ev, _err
    progress("Analyzing music + extracting replay "
             "events (parallel, fix218)...")
    with ThreadPoolExecutor(max_workers=3) as _ex218:
        _f_music218 = _ex218.submit(_music218)
        _f_refs218 = _ex218.submit(_refs218)
        _f_replay218 = _ex218.submit(_replay218)
        analysis = _f_music218.result()
        _refs218_res, _refs218_exc = _f_refs218.result()
        _events218, _replay218_exc = \
            _f_replay218.result()
    _par_wall218 = round(time.monotonic() - _t_par218, 2)
    _par_sum218 = round(sum(_par218.values()), 2)
    progress(
        f"  [SPEED218] parallel_prep music="
        f"{_par218.get('music_s')}s replay="
        f"{_par218.get('replay_s')}s refs="
        f"{_par218.get('refs_s')}s wall={_par_wall218}s "
        f"serial_sum={_par_sum218}s saved_est="
        f"{round(_par_sum218 - _par_wall218, 2)}s")
    t1 = time.monotonic()
    if not isinstance(analysis, dict):
        analysis = {}
    analysis["bpm"] = _safe_float(analysis.get("bpm"), 120.0)
    analysis["beats"] = _float_list(
        analysis.get("beats"), sort=True)[:100000]
    analysis["downbeats"] = _float_list(
        analysis.get("downbeats"), sort=True)[:100000]
    analysis["energy_curve"] = _float_list(
        analysis.get("energy_curve"))[:100000]
    analysis["duration"] = max(
        0.0, _safe_float(analysis.get("duration"), 0.0))
    timings["music_analysis"] = round(
        time.monotonic() - t1, 2)
    progress(
        f"  BPM {analysis['bpm']:.0f}, "
        f"{len(analysis['beats'])} beats, "
        f"{analysis['duration']:.1f}s "
        f"({analysis.get('engine', '?')}"
        f"{', cache' if analysis.get('cache_hit') else ''})")
    # fix101: janetto/lolnam reference frames auto-build
    # (fix218: ran in parallel above).
    try:
        if _refs218_exc is not None:
            raise _refs218_exc
        _refs = _refs218_res
        if _refs.get("ready"):
            progress(
                "  [REFS] janetto/lolnam参照: "
                + ", ".join(f"{k}={v}" for k, v in
                            (_refs.get("categories") or {}).items()
                            if v))
        else:
            progress("  [REFS] janetto/lolnam参照: 未構築"
                     "（janetto_refs/ に動画/フレームを置くと"
                     "自動構築）")
    except Exception as _exc:
        progress(f"  [REFS] 参照確認をスキップ: {_exc}")
    # fix218: replay extraction ran in parallel above.
    replay_diag = _replay_diag218
    try:
        if _replay218_exc is not None:
            raise _replay218_exc
        events = _events218
    except Exception as exc:
        progress(f"  [WARN] replay parse failed: "
                 f"{type(exc).__name__}: {exc}")
        replay_diag["reason"] = (
            f"replay parse failed: {type(exc).__name__}: {exc}")
        events = []
    if not isinstance(events, list):
        events = []
    events = [e for e in events if isinstance(e, dict)]
    timings["replay_parse"] = _par218.get(
        "replay_s", round(time.monotonic() - t1, 2))
    timings["music_analysis"] = _par218.get(
        "music_s", timings.get("music_analysis"))
    timings["parallel_prep_wall"] = _par_wall218
    timings["parallel_prep_saved_est"] = round(
        _par_sum218 - _par_wall218, 2)
    if not isinstance(replay_diag, dict):
        replay_diag = {}
    _kills_now = [e for e in events if e.get("type") == "kill"]
    if not _kills_now and rec_ok and not replayonly:
        # Recording-only / DOR folder input: TotalEvents.json has the kill
        # times (ChampionKill/EventTime) even when no .rofl replay is open.
        try:
            _ctx_ev = _killscene.load_dor_context(str(recording_path))
            _dor_kills = (_ctx_ev.get("events")
                          if isinstance(_ctx_ev, dict) else None)
            if _dor_kills:
                events = _finalize_extraction_events(_dor_kills, [], [])
                replay_diag["source"] = "dor_json_total_events_auto"
                replay_diag["reason"] = None
                replay_diag["complete"] = True
                replay_diag["kills"] = len(_dor_kills)
                progress(
                    f"  [EVENTS] 録画フォルダの DOR TotalEvents.json から "
                    f"{len(_dor_kills)} kills を取得")
        except Exception as _exc:
            progress(f"  [WARN] DOR TotalEvents 読み込み失敗: {_exc}")
    if replay_diag.get("source"):
        progress(f"  events source: {replay_diag.get('source')} "
                 f"(complete={bool(replay_diag.get('complete'))})")
    for warning in replay_diag.get("warnings") or []:
        if warning:
            progress(f"  [EVENTS] {warning}")
    _ev_reason = replay_diag.get("reason")
    if _ev_reason:
        progress(f"  [WARN] {_ev_reason}")
    # fix96: 主人公キャラ指定。選択プレイヤーのキルだけを使う。
    # 0件なら別人のキルで誤魔化さず、理由を出して止める。
    _target_player = cfg.get("target_player")
    if _target_player:
        try:
            from .player_select import filter_events_for_player
        except ImportError:
            from player_select import filter_events_for_player
        events, _kb, _ka = filter_events_for_player(
            events, _target_player)
        progress(
            f"  [PLAYER] 主人公: {_target_player} "
            f"(キル {_kb}件 -> {_ka}件)")
        if _ka == 0:
            raise ValueError(
                f"選択したプレイヤー「{_target_player}」のキルが"
                "0件です。主人公キャラを選び直してください。")
        # fix171: protagonist champion for the champion/skin
        # dictionary material (AI material only).  Roster
        # from DOR input or the live replay client; failure
        # just leaves the material empty.
        try:
            from .player_select import load_roster, \
                normalize_name
            _roster, _rsrc, _rdef = load_roster(
                recording_path, replay_path)
            _want = normalize_name(
                str(_target_player).split("#")[0])
            for _pl in _roster or []:
                if normalize_name(
                        _pl.get("game_name")) == _want and \
                        _pl.get("champion"):
                    cfg["protagonist_champion"] = \
                        _pl["champion"]
                    progress(
                        "  [CHAMPION] 主人公="
                        f"{_pl['champion']} "
                        f"(roster={_rsrc})")
                    break
        except Exception as _ch_exc:
            progress(f"  [CHAMPION] roster取得失敗: {_ch_exc}")
    kills = [e for e in events if e.get("type") == "kill"]
    skills = [e for e in kills if e.get("skillshot")]
    progress(f"  {len(kills)} kills, "
             f"{len(skills)} skillshots")
    if not kills:
        if not _ev_reason:
            progress("  [WARN] キルイベントを取得できませんでした"
                     "（理由不明）。リプレイが再生中か確認してください")
        progress("  [WARN] キル0件のため、音楽ビートのみで"
                 "1ショットのフォールバックになります")
    # fix99: the AI directs everything first (music segment,
    # kill selection/order, camera, effects, colour, ramps,
    # skillshot emphasis).  Rules below are fallback only.
    _default_ai_model = _configured_ai_model()
    master = None
    # fix122: AI master inference was outside Timings
    # (montage_17: 622s invisible).  Always record it.
    _prog219.done("parallel_prep"); _prog219.start("ai_master")
    _t_ai_master = time.monotonic()
    if kills:
        try:
            from .ai_director import ask_ai_master_plan
            master = ask_ai_master_plan(
                analysis, kills, cfg, progress)
        except Exception as exc:
            progress(f"  [AI-MASTER] skipped: "
                     f"{type(exc).__name__}: {exc}")
            master = None
    timings["ai_master"] = round(
        time.monotonic() - _t_ai_master, 2)
    # fix105 (Aimin): AIで作成できないときはクリップを作成しない。
    # ルールfallbackで完成扱い禁止。production (UI/CLI) は
    # ai_required=True でここでエラー停止する (撮影/描画前)。
    if cfg.get("ai_required") and not master:
        # fix147: name the real cause (validation gate vs
        # Ollama down); montage_33 blamed Ollama while it was
        # up and shot-010 fx_min had failed validation.
        _ai_reason = ""
        try:
            from . import ai_director as _ad
            _ai_reason = _ad.LAST_AI_MASTER_ERROR
        except Exception as _exc:
            _except_log("ai_master_error_read", _exc,
                        progress, once=True)
            _ai_reason = ""
        raise RuntimeError(
            "AI演出 (AI-MASTER) を取得できなかったため、"
            "クリップを作成せず中止しました。"
            + (f"原因: {_ai_reason}。"
               if _ai_reason else
               f"Ollamaが起動して{_default_ai_model}が"
               "使えるか確認してください。")
            + "もう一度生成してください。"
            "（ルールfallbackでは作りません）")
    t1 = time.monotonic()
    if master:
        progress("Music segment + kill order: AI master plan")
        segment = build_music_segment(
            analysis, master["music_start"],
            master["music_duration"])
    else:
        progress("Selecting music segment (rule fallback)...")
        segment = select_music_segment(
            analysis, cfg["target_duration_seconds"],
            cfg["climax_position"])
    _prog219.done("ai_master"); _prog219.start("segment_planning")
    timings["segment_selection"] = round(
        time.monotonic() - t1, 2)
    progress(
        f"  {segment['start']:.1f}-{segment['end']:.1f}s "
        f"({segment['duration']:.1f}s, "
        f"score {segment['score']:.2f}, "
        f"candidates={segment.get('candidate_count', 0)}, "
        f"reason={segment.get('selection_reason', '?')})")
    t1 = time.monotonic()
    progress("Planning shots...")
    if master:
        _selected = [kills[i] for i in master["kill_order"]]
        shot_plan = plan_shots(
            events, segment, cfg, selected_kills=_selected,
            edit_plan=master.get("edit_plan"),
            progress=progress)
        try:
            from .ai_director import apply_master_shots
            shot_plan = apply_master_shots(shot_plan, master)
            progress(
                "  [AI-MASTER] per-shot direction applied "
                f"(applied={shot_plan.get('ai_director', {}).get('applied_fields', 0)})")
        except Exception as exc:
            progress(f"  [AI-MASTER] apply failed: {exc}")
            if cfg.get("ai_required"):
                raise RuntimeError(
                    "AI per-shot direction apply failed; "
                    "not completing with rule plan (fix210): "
                    f"{type(exc).__name__}: {exc}") from exc
    else:
        shot_plan = plan_shots(events, segment, cfg,
                              progress=progress)
    if isinstance(shot_plan, dict):
        shot_plan["sources"] = {
            "recording": str(recording_path) if rec_ok else None,
            "replay": str(replay_path) if rep_ok else (str(rofl_path) if rep_film_ok else None),
        }
    timings["planning"] = round(
        time.monotonic() - t1, 2)
    if shot_plan.get("shots"):
        s0 = shot_plan["shots"][0]
        shot_dur = round(
            _safe_float(s0.get("output_end"), 0.0)
            - _safe_float(s0.get("output_start"), 0.0), 2)
        progress(
            f"  {len(shot_plan['shots'])} shots "
            f"(shot_dur={shot_dur}s, "
            f"from {len(kills)} kills)")
    # One generation produces BOTH versions when materials allow:
    #   replayonly = pure 3D replay (never touches the recording)
    #   multiangle = recording intro/transition + 3D replay kills/skills/finale
    # Each version gets its own AI director, camera solve, render and critic.
    if legacy_single:
        run_specs = [(None, out_mp4, cfg)]
    else:
        run_specs = [(v, version_paths[v], copy.deepcopy(cfg))
                     for v in versions]
        for _vn, _vp, _vc in run_specs:
            _vc["replayonly_mode"] = (_vn == "replayonly")
    outputs = {}
    version_results = {}
    version_errors = {}
    successful_plans = {}
    for version_name, target_path, vcfg in run_specs:
        label = version_name or "single"
        tag = f"[{version_name}] " if version_name else ""
        progress(f"  [TWOVIEW] ===== {version_name or 'single'} 版を生成 =====")
        vplan = copy.deepcopy(shot_plan) if isinstance(shot_plan, dict) \
            else {}
        v_timings = {}
        if version_name == "replayonly":
            # Purity: the recording is not even referenced in the plan.
            vplan["sources"] = {
                "recording": None,
                "replay": str(replay_path) if rep_ok else (str(rofl_path) if rep_film_ok else None),
            }
            v_source = str(replay_path) if rep_ok else (str(rofl_path) if rep_film_ok else source_video)
        elif version_name == "multiangle":
            vplan["sources"] = {
                "recording": str(rec_video) if rec_ok else None,
                "replay": str(replay_path) if rep_ok else (str(rofl_path) if rep_film_ok else None),
            }
            v_source = str(rec_video) if rec_ok else source_video
        else:
            if not isinstance(vplan.get("sources"), dict):
                vplan["sources"] = {"recording": None, "replay": None}
            v_source = source_video
        try:
            # Map match-time kills to the actual recording source BEFORE the
            # AI director/camera solve so replacements are seen consistently.
            if version_name == "replayonly" or (
                    legacy_single and replayonly):
                vplan["kill_mapping"] = {
                    "mode": "replayonly", "reason": "replayonly",
                    "mapped": [], "replacements": [], "warnings": [],
                }
            elif version_name == "multiangle" and rec_ok and \
                    isinstance(vplan, dict):
                progress(f"  {tag}[MAPPING] 録画素材のキル位置を対応付け...")
                vplan, _mapping_diag = apply_kill_mapping(
                    vplan, v_source, vcfg, events=events,
                    # fix103: Replay API filming path also counts
                    # as replay present; otherwise 3D-decision
                    # shots get recording-mapped / replaced.
                    progress=progress,
                    replay_present=rep_ok or rep_film_ok)
            else:
                if isinstance(vplan, dict):
                    vplan["kill_mapping"] = {
                        "mode": "replayonly" if replayonly else "skipped",
                        "reason": ("replayonly" if replayonly
                                   else "recording not used"),
                        "mapped": [], "replacements": [], "warnings": [],
                    }
            progress(
                f"  {tag}[CFG] ai_director={vcfg.get('ai_director')}, "
                f"env={os.environ.get('MONTAGE_AI_DIRECTOR', '1')}, "
                f"model={_default_ai_model}, "
                f"vlm_model={vcfg.get('vlm_model')}")
            _prog219.done("segment_planning"); _prog219.start("ai_director")
            t1 = time.monotonic()
            _rule_music = vplan.get("music")
            if isinstance(vplan.get("ai_master"), dict):
                # fix99: one AI master plan directs both versions;
                # sources differ, presentation is the AI's call.
                progress(f"  {tag}[AI-MASTER] direction already "
                         "decided by AI (music/kills/camera/"
                         "effects), executing")
            try:
                if isinstance(vplan.get("ai_master"), dict):
                    raise _MasterAlreadyApplied()
                progress(f"  {tag}AI director judgment...")
                from .ai_director import apply_ai_director
                _ai_plan = apply_ai_director(vplan, vcfg, progress)
                _ai_shots = (_ai_plan.get("shots")
                             if isinstance(_ai_plan, dict) else None)
                if isinstance(_ai_shots, list) and _ai_shots and all(
                        isinstance(sh, dict) for sh in _ai_shots):
                    vplan = _ai_plan
                    if not isinstance(vplan.get("music"), dict) \
                            or not vplan.get("music"):
                        if vcfg.get("ai_required"):
                            # fix210: no rule music-plan
                            # restoration in production.
                            raise RuntimeError(
                                "AI演出のmusicが無いため、"
                                "ルール音楽計画で補完せず"
                                "中止しました（AI必須）")
                        vplan["music"] = _rule_music
                else:
                    progress(f"  {tag}[WARN] AI director returned no plan, "
                             "keeping rule-based plan")
            except _MasterAlreadyApplied:
                pass
            except Exception as exc:
                # 非AI必須 (ai_required=False) のテスト/直接呼び出しだけ
                # ルールベースで続行。主経路は下の raise で中止する
                # (決して ornith 等の別モデルへ黙ってフォールバックしない)
                progress(f"  {tag}[WARN] AI director skipped: "
                         f"{type(exc).__name__}: {exc}")
                if vcfg.get("ai_required") and not isinstance(
                        vplan.get("ai_master"), dict):
                    raise RuntimeError(
                        "AI演出 (AI director) を取得できなかったため、"
                        "クリップを作成せず中止しました: "
                        f"{type(exc).__name__}: {exc}。"
                        f"Ollama/{_default_ai_model}を確認してください。"
                        "（ルールfallbackでは作りません）") from exc
            v_timings["ai_director"] = round(
                time.monotonic() - t1, 2)
            ai_info = vplan.get("ai_director")
            if not isinstance(ai_info, dict):
                ai_info = {}
            if vcfg.get("ai_required") and not (
                    isinstance(vplan.get("ai_master"), dict)
                    or ai_info.get("enabled")):
                raise RuntimeError(
                    "AI演出 (AI director) を取得できなかったため、"
                    "クリップを作成せず中止しました。Ollama/"
                    f"{_default_ai_model}を確認してください。"
                    "（ルールfallbackでは作りません）")
            ai_model = ai_info.get("model") or _default_ai_model
            progress(
                f"  {tag}[AI] final: enabled={ai_info.get('enabled')}, "
                f"model={ai_model}, "
                f"applied={ai_info.get('applied_fields', 0)}, "
                f"error={ai_info.get('error', '')}")
            _prog219.done("ai_director"); _prog219.start("camera_solve")
            t1 = time.monotonic()
            progress(f"  {tag}Solving camera keyframes...")
            try:
                _cam_plan = solve_camera_for_shots(vplan, vcfg)
                if isinstance(_cam_plan, dict):
                    vplan = _cam_plan
            except Exception as exc:
                progress(f"  {tag}[WARN] camera solve skipped: {exc}")
                if vcfg.get("ai_required"):
                    raise RuntimeError(
                        "camera solve failed; not completing "
                        "without AI camera (fix210): "
                        f"{type(exc).__name__}: {exc}") from exc
            v_timings["camera_solve"] = round(
                time.monotonic() - t1, 2)
            _prog219.done("camera_solve"); _prog219.start("source_assign")
            t1 = time.monotonic()
            progress(f"  {tag}Assigning render sources...")
            # replayonly: 3D replay only.  multiangle: recording + replay,
            # with recording original framing and replay-only resize.
            # fix92: film 3D shots from .rofl via Replay API when no
            # pre-recorded 3D video. Shared cache across versions.
            if rep_film_ok and not rep_ok and version_name in ("replayonly", "multiangle"):
                # fix237 preflight: never start filming a
                # plan with an execution-required hole.
                if vcfg.get("ai_required"):
                    _exec237 = filming_execution_problems237(
                        vplan.get("shots")
                        if isinstance(vplan, dict) else [])
                    if _exec237:
                        raise RuntimeError(
                            "撮影実行必須フィールド欠落 "
                            f"{_exec237} のため撮影を開始しません"
                            "（AI段階で該当ショットだけ再判断"
                            "してください fix237）")
                    progress(
                        "  [FILM-PREFLIGHT] execution fields "
                        "ok for all shots (fix237)")
                try:
                    _film_3d_shots(vplan, version_name, target_path, progress, cfg=vcfg)
                except Exception as _fexc:
                    progress(f"  {tag}[WARN] [FILM] 撮影失敗: {_fexc}")
                    # fix210: multiangle filming failure must
                    # not silently become a recording-only
                    # completion when AI direction is required.
                    if version_name == "replayonly" or \
                            vcfg.get("ai_required"):
                        raise
            vplan, render_diag = assign_render_sources(
                vplan, v_source, vcfg, progress)
            v_timings["source_assign"] = round(
                time.monotonic() - t1, 2)
            _final_shots = (vplan.get("shots")
                            if isinstance(vplan, dict) else None)
            _dups = _killscene.detect_duplicate_intervals(
                _final_shots if isinstance(_final_shots, list) else [])
            if _dups:
                _lines = [
                    f"{d.get('a')} と {d.get('b')}: "
                    f"overlap={d.get('overlap')}s ({d.get('source')})"
                    for d in _dups[:5]]
                progress(f"  {tag}[ERROR] 同一区間の重複ショットを検出: "
                         + " / ".join(_lines))
                raise RuntimeError(
                    "同一区間の重複ショットを検出したため出力を中止しました: "
                    + " / ".join(_lines))
            if on_plan is not None:
                try:
                    on_plan(vplan)
                except Exception as _exc:
                    _except_log("on_plan_callback", _exc,
                                progress)
            _prog219.done("source_assign"); _prog219.start("render")
            t1 = time.monotonic()
            progress(f"  {tag}Rendering final MP4 -> {target_path}")
            final = render_final_mp4(
                vplan, v_source, audio_file,
                target_path, vcfg, progress)
            v_timings["render"] = round(
                time.monotonic() - t1, 2)
            # fix122: render breakdown sub-keys
            if isinstance(vplan.get("render_timings"), dict):
                v_timings["render_detail"] =                     vplan["render_timings"]
            # fix125: filming / capture-pass critic detail
            if isinstance(vplan.get("film_timings"), dict):
                v_timings["film_detail"] = \
                    vplan["film_timings"]
            v_timings["ai_critic"] = round(
                _safe_float((v_timings.get("render_detail")
                             or {}).get("critic"), 0.0)
                + _safe_float((v_timings.get("film_detail")
                               or {}).get(
                                   "capture_pass_critic_s"),
                              0.0), 2)
            _critic = vplan.get("critic")
            _unrated = _log_critic_summary(
                version_name or "", _critic, vcfg, progress)
            _critic_model = (
                _critic.get("model") if isinstance(_critic, dict)
                else None) or vcfg.get("vlm_model")
            if isinstance(_critic, dict) and not _critic.get("model"):
                _critic = dict(_critic)
                _critic["model"] = _critic_model
            _critic_complete = bool(
                isinstance(_critic, dict)
                and not _unrated
                and _critic.get("enabled", True) is not False
                and _safe_int(_critic.get("evaluated"), 0) > 0)
            v_timings["total"] = round(time.monotonic() - t0, 2)
            progress("  [STAGE-TIMING] "
                     + _stage_timing_summary(v_timings)
                     + f" render_detail={v_timings.get('render_detail')}"
                     + f" film_detail={v_timings.get('film_detail')}")
            timings.update(v_timings)
            outputs[label] = final
            successful_plans[label] = vplan
            version_results[label] = {
                "version": version_name or "single",
                "output": final,
                "shots": vplan.get("shots") or [],
                "ai_director": vplan.get("ai_director"),
                "ai_model": ai_model,
                "critic": _critic,
                "critic_model": _critic_model,
                "critic_unrated": bool(_unrated),
                "critic_complete": _critic_complete,
                "render_sources": render_diag,
                "kill_mapping": vplan.get("kill_mapping"),
                "lut_audit": vplan.get("lut_audit"),
                "timings": v_timings,
            }
        except Exception as exc:
            _msg = f"{type(exc).__name__}: {exc}"
            version_errors[label] = _msg
            progress(f"  {tag}[ERROR] {label} 版の生成に失敗: {_msg}")
            if legacy_single or len(run_specs) <= 1:
                raise
            continue
    if not outputs:
        _details = "; ".join(
            f"{k}: {v}" for k, v in version_errors.items()) or "unknown"
        raise RuntimeError(
            f"全バージョンの生成に失敗しました: {_details}")
    _prefer = ("multiangle", "replayonly", "single")
    _chosen_label = next(
        (k for k in _prefer if k in successful_plans),
        next(iter(successful_plans)))
    _chosen_plan = successful_plans[_chosen_label]
    _chosen_res = version_results[_chosen_label]
    _main_output = outputs[_chosen_label]
    for _label, _msg in version_errors.items():
        progress(f"  [WARN] [twoview] {_label} 版は失敗: {_msg}")
    if versions:
        progress(
            "  [TWOVIEW] 出力: "
            + ", ".join(f"{k}={v}" for k, v in outputs.items()))
    timings["total"] = round(
        time.monotonic() - t0, 2)
    # fix125: timings.update(v_timings) kept only the last
    # version; keep every version and the AI inference total
    # (master + per-version director + critic) explicit.
    timings["versions"] = {
        k: v.get("timings") for k, v in version_results.items()
        if isinstance(v, dict)}
    timings["ai_total"] = round(
        _safe_float(timings.get("ai_master"), 0.0)
        + sum(_safe_float((v.get("timings") or {}).get(
                  "ai_director"), 0.0)
              + _safe_float((v.get("timings") or {}).get(
                  "ai_critic"), 0.0)
              for v in version_results.values()
              if isinstance(v, dict)), 2)
    progress(
        f"  [SPEED218] probe_cache="
        f"{dict(_PROBE_CACHE_STATS218)} "
        f"hit_rate={_cache_hit_rate(_PROBE_CACHE_STATS218['hit'], _PROBE_CACHE_STATS218['hit'] + _PROBE_CACHE_STATS218['miss'])}")
    progress(f"  Timings: {timings}")
    # fix145 speed visibility (targets for montage_32; quality
    # is never traded for speed): ai_master<=250 source_assign
    # (filming)<=280 round2<=150 total<=1200.
    progress(
        f"  [SPEED] total={timings.get('total')}s "
        f"ai_master={timings.get('ai_master')}s "
        f"source_assign={timings.get('source_assign')}s "
        f"render={timings.get('render')}s "
        f"critic={timings.get('ai_critic')}s "
        f"render_detail={_chosen_plan.get('render_timings')} "
        "(targets total<=1200 ai_master<=250 "
        "source_assign<=280)")
    # fix100: save the AI direction record next to the outputs
    _prog219.done("render"); _prog219.start("finalize")
    _direction_json = write_direction_json(
        build_direction_record(
            _chosen_plan, master, segment, outputs,
            version_results, cfg, audio_file),
        outputs, progress)
    _prog219.done("finalize"); _prog219.finish("done")
    return {
        "direction_json": _direction_json,
        "output": _main_output,
        "outputs": outputs,
        "versions": version_results,
        "skipped_versions": skipped_versions,
        "errors": version_errors,
        "critic_unrated": bool(_chosen_res.get("critic_unrated")),
        "critic_complete": bool(_chosen_res.get("critic_complete")),
        "shots": _chosen_plan.get("shots") or [],
        "music": _chosen_plan.get("music") or {},
        "analysis": analysis,
        "events": events,
        "replay_events": replay_diag,
        "ai_director": _chosen_plan.get("ai_director"),
        "ai_model": _chosen_res.get("ai_model") or _default_ai_model,
        "critic": _chosen_plan.get("critic"),
        "critic_model": _chosen_res.get("critic_model")
                        or cfg.get("vlm_model"),
        "render_sources": _chosen_res.get("render_sources"),
        "kill_mapping": _chosen_plan.get("kill_mapping"),
        "lut_audit": _chosen_plan.get("lut_audit"),
        "adaptation": adapt_info,
        "target_player": cfg.get("target_player"),
        "timings": timings,
    }



def one_click_pipeline(*args, **kwargs):
    """fix221 wrapper: any exception is recorded in the
    progress file as finish("failed", error) before it
    propagates; a failed run never stays "running"."""
    globals()["_ACTIVE_PROGRESS221"] = None
    try:
        return _one_click_pipeline_impl(*args, **kwargs)
    except BaseException as _exc221:
        _prog221 = globals().get("_ACTIVE_PROGRESS221")
        if _prog221 is not None:
            try:
                _prog221.fail(
                    f"{type(_exc221).__name__}: {_exc221}")
            except Exception:
                pass
        raise


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        description="One-click montage: replay/recording + music -> MP4")
    ap.add_argument("--replay")
    ap.add_argument("--recording")
    ap.add_argument("--recording-dir")  # fix91: folder selection
    ap.add_argument("--music", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--player",
                    help="主人公プレイヤー名 (その人のキルだけ使う)")
    args = ap.parse_args(argv)
    try:
        result = one_click_pipeline(
            replay_path=args.replay,
            recording_path=args.recording,
            recording_dir=args.recording_dir,
            audio_file=args.music,
            out_mp4=args.output,
            config={"target_player": args.player,
                    "ai_required": True})
    except KeyboardInterrupt:
        _safe_print("[montage] 中断されました")
        return 130
    except Exception as exc:
        _safe_print(f"[montage] エラー: "
                    f"{type(exc).__name__}: {exc}")
        return 1
    _safe_print(f"[montage] Done: {result['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# --- DeepSeek web fix92 diff (verbatim) ---
def _build_shot_filters(shot, cfg, kill_rel, fps,
                        use_gpu_lut=False):
    """fix92: per-shot フィルタ式リスト（3D版から再利用）。

    fix129: use_gpu_lut=True swaps the CPU lut3d segment for
    the measured libplacebo segment; the caller must add
    _vulkan_device_args() to the ffmpeg command and keep a
    CPU-segment fallback retry.
    """
    bar = _cinema_bar222(shot, cfg)  # fix222 AI fraction
    w, h = cfg["resolution"]
    filters = []
    lut = _select_lut(shot, cfg)  # fix109: AI choice only
    if lut:
        # fix110: cube only; the extra program curves double-
        # graded colour on top of the LUT.
        filters.append(_lut_filter_segment(lut, use_gpu_lut))
    filters.append(f"fps={fps}")
    z_expr = _build_zoom_expr(
        shot, kill_rel, kill_rel + 1.2, fps, cfg)
    kf_a = max(0.0, kill_rel - 0.04)
    kf_b = kill_rel + 0.04
    shake_scale = shot.get("ai_shake", 1.0)
    shake_amp = min(14.0, cfg.get("shake_amplitude", 10.0)
                    * _clamp(shake_scale, 0.0, SHAKE_CAP, 1.0))
    shake_freq = _shake_freq_rad(cfg)
    if shake_amp > 0.5:
        shake_x = (
            f"if(between(in_time,{kf_a:.3f},"
            f"{kf_b + 0.08:.3f}),"
            f"{shake_amp}*sin((in_time-{kf_a:.3f})*"
            f"{shake_freq}),0)")
        shake_y = (
            f"if(between(in_time,{kf_a:.3f},"
            f"{kf_b + 0.08:.3f}),"
            f"{shake_amp}*sin((in_time-{kf_a:.3f})*"
            f"{shake_freq * 1.3:.0f}),0)")
    else:
        shake_x = shake_y = "0"
    filters.append(_zoom_filter(
        z_expr, shake_x, shake_y, w, h, fps, cfg))
    is_skill = shot.get("skillshot")
    # fix125: same smooth execution as _render_shot_base.
    # Was: between() brightness/saturation steps (on/off =
    # flicker shape), uncapped flash (default 0.45), and
    # ai_skillshot_emphasis/timing/color ignored entirely.
    kfb = _clamp(shot.get("ai_flash_brightness"), 0.0,
                 FLASH_RENDER_CAP,
                 cfg.get("kill_flash_brightness",
                         KILL_FLASH_DEFAULT))
    _ss_fx = _skillshot_fx(shot, kill_rel, cfg=cfg)
    _ss_pulse = _skillshot_pulse(shot, kill_rel, cfg=cfg)
    bright = (f"{kfb:.3f}*exp(-pow((t-{kill_rel:.3f})"
              f"/0.09,2))")
    eq_parts = [f"brightness='{bright}'"]
    _sat = _safe_float(shot.get("ai_saturation"))
    if _sat is None and is_skill:
        _sat = cfg.get("skillshot_saturation", 1.35)
    if _sat is not None:
        _sat_v = _clamp(_sat, SATURATION_BASE_RANGE[0],
                        SATURATION_BASE_RANGE[1], 1.0)
        _sat_expr = f"{_sat_v:.3f}"
        if _ss_pulse and _ss_pulse[1] > 0:
            _sat_expr += (
                f"+{_ss_pulse[1]:.3f}*exp(-pow("
                f"(t-{_ss_pulse[0]:.3f})/0.24,2))")
        eq_parts.append(f"saturation='{_sat_expr}'")
    _con = _safe_float(shot.get("ai_contrast"))
    if _con is None and is_skill:
        _con = cfg.get("skillshot_contrast", 1.08)
    if _con is not None:
        _con_v = _clamp(_con, CONTRAST_RANGE[0],
                        CONTRAST_RANGE[1], 1.0)
        eq_parts.append(f"contrast={_con_v:.3f}")
    filters.append(f"eq={':'.join(eq_parts)}:eval=frame")
    # fix119 kill effects beyond the bright family; fix120
    # defined _ke here (NameError on the render_3d path).
    # fix130: up to 2 mapped kill effects execute via the
    # shared builder, same safety clamps as _render_shot_base
    # (this path has no motion-blur tmix layer).
    _effs = _effective_kill_effects(shot)
    _ke_names = [e for e, _s in _effs]
    _ke = _ke_names[0] if _ke_names else None
    _log_kill_effects_130(shot, _effs)
    if cfg.get("ai_required") and (
            (not _ke_names and "ai_kill_effect" not in (
                shot.get(
                    "ai_presentation_dropped_incomplete")
                or [])) or any(
                e not in _VALID_KILL_EFFECTS_130
                for e in _ke_names)):
        raise RuntimeError(
            f"{shot.get('shot_id')}: ai_kill_effect missing/invalid"
            " (AI required, not rendering)")
    _blur_dropped = _blur_budget_dropped(
        shot, _effs, include_motion_blur=False)
    _opacity_budget = _glow_opacity_budget(
        shot, kill_rel, cfg=cfg,
        bloom_default=(cfg.get("bloom_opacity", 0.26)
                       if "light_streak" in _ke_names
                       else 0.0))
    if "monochrome_flash" in _ke_names:
        # fix120: same >=100ms gaussian envelope as the main
        # path (saturation -> ~0 at the kill, no on/off step).
        filters.append(
            "eq=saturation='1-0.92*exp(-pow("
            f"(t-{kill_rel:.3f})/0.11,2))':eval=frame")
    if "ca_pulse" in _ke_names:
        # fix130: ca_pulse as second effect also executes
        # here (main path already had the CA layer)
        _ca = int(_clamp(cfg.get("kill_ca_shift"), 0, 6,
                         DEFAULT_CONFIG["kill_ca_shift"]))
        if _ca <= 0:
            _ca = 6  # fix145 chromatic clamp <=6px
        if _ca > 0:
            filters.append(
                f"rgbashift=rh={min(6, _ca)}"
                f":bh=-{min(6, _ca)}:"
                f"enable='lt(abs(t-{kill_rel:.3f}),0.12)'")
    filters.extend(_kill_effect_filters(
        _effs, shot, kill_rel, w, h, cfg=cfg,
        dropped=_blur_dropped,
        opacity_budget=_opacity_budget))
    # fix125: techniques + color_wash for every kill effect
    filters.extend(_technique_extra_filters(
        shot, kill_rel, cfg=cfg, w=w, h=h,
        dropped=_blur_dropped,
        opacity_budget=_opacity_budget))
    _wash = _skillshot_wash_filter(_ss_fx)
    if _wash:
        filters.append(_wash)
    filters.extend(_effect_peak_filters(shot))
    filters.append(
        f"drawbox=x=0:y=0:w=iw:h=ih*{bar}:"
        "color=black:t=fill")
    filters.append(
        f"drawbox=x=0:y=ih*{1 - bar}:w=iw:h=ih*{bar}:"
        "color=black:t=fill")
    if cfg.get("vignette"):
        filters.append(f"vignette={cfg['vignette']}")
    if cfg.get("film_grain", 0) > 0:
        filters.append(
            f"noise=alls={cfg['film_grain']}:allf=t+u")
    # fix120: color_invert needs a split graph, same as
    # _render_shot_base (fix130: light_streak already ran in
    # _kill_effect_filters).  The caller joins the list with
    # commas, so the graph rides as one element.
    if "color_invert" in _ke_names:
        _st = max(0.0, kill_rel - 0.12)
        filters.append(
            "format=gbrp,split[isrc][ibase];"
            "[isrc]negate,format=yuva420p,"
            f"fade=t=in:st={_st:.3f}:d=0.12:alpha=1,"
            f"fade=t=out:st={kill_rel + 0.02:.3f}:d=0.12:"
            "alpha=1[inv];"
            "[ibase][inv]overlay=format=auto,"
            "format=yuv420p")
    elif _ss_fx and cfg.get("bloom_enabled", True):
        # fix125 fx_skill_glow; fix130 opacity from the
        # 0.18 bloom+glow+aura budget (bloom spent by a
        # light_streak graph is not spent twice)
        sigma = _clamp(cfg.get("bloom_sigma"), 0.0, 200.0, 18.0)
        _op = _opacity_budget["glow"] + (
            0.0 if "light_streak" in _ke_names
            else _opacity_budget["bloom"])
        filters.append(_skillshot_glow_graph(
            _ss_fx, w, h, sigma, opacity=_op))
    else:
        filters.append("format=yuv420p")
    return filters
