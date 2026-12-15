"""One-click montage pipeline (fix91: 再監査・実機堅牢化)."""
from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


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
    if len(fc) <= 6000:
        yield ["-filter_complex", fc]
        return
    fd, name = tempfile.mkstemp(prefix="montage-fc-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(fc)
        yield ["-filter_complex_script", name]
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
        detail = " / ".join(tail[-3:]) if tail else "(stderrなし)"
        raise RuntimeError(
            f"{cmd[0]} が終了コード {proc.returncode} で失敗: "
            f"{detail[:500]}")
    return proc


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
            ("pre_kill_seconds", 0.0, 60.0),
            ("post_kill_seconds", 0.0, 30.0),
            ("min_shot_seconds", 0.1, 60.0),
            ("pre_roll_freeze_max", 0.0, 60.0),
            ("cinema_bar_fraction", 0.0, 0.45),
            ("punch_normal", 0.0, 1.0),
            ("punch_finale", 0.0, 1.0),
            ("skillshot_saturation", 0.0, 3.0),
            ("skillshot_contrast", 0.0, 3.0),
            ("fade_in_seconds", 0.0, 10.0),
            ("fade_out_seconds", 0.0, 10.0),
            ("beat_snap_tolerance", 0.0, 2.0),
            ("game_audio_buildup_vol", 0.0, 4.0),
            ("game_audio_kill_vol", 0.0, 4.0),
            ("game_audio_normal_vol", 0.0, 4.0),
            ("game_volume", 0.0, 4.0),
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
    out["kill_ca_shift"] = int(_clamp(
        out.get("kill_ca_shift"), 0, 64, d["kill_ca_shift"]))
    out["film_grain"] = int(_clamp(
        out.get("film_grain"), 0, 100, d["film_grain"]))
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
    out["critic_max_rounds"] = int(_clamp(
        out.get("critic_max_rounds"), 0, 5, d["critic_max_rounds"]))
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
    for key in ("ai_director", "replayonly_mode", "bloom_enabled",
                "zoom_breath_enabled", "critic_enabled",
                "use_janetto_refs"):
        out[key] = _safe_bool(out.get(key), d[key])
    for key in ("vlm_model", "vlm_url"):
        _v = out.get(key)
        if not isinstance(_v, str) or not _v.strip() \
                or "\x00" in _v:
            out[key] = d[key]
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


FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
FPS = 60

XFADE_DURATION = 0.30
KILL_FLASH_SECONDS = 0.08
SKILLSHOT_ZOOM_BOOST = 1.40
PARALLEL_WORKERS = 4

DEFAULT_CONFIG = {
    "resolution": (1920, 1080),
    "fps": FPS,
    "target_duration_seconds": (20.0, 40.0),
    "climax_position": (0.70, 0.95),
    "pre_kill_seconds": 5.0,
    "post_kill_seconds": 1.2,
    "min_shot_seconds": 1.6,
    "pre_roll_freeze_max": 5.0,
    "cinema_bar_fraction": 0.125,
    "vignette": "PI/5",
    "film_grain": 3,
    "zoom_into_kill": (1.00, 1.07),
    "zoom_finale": (1.00, 1.10),
    "punch_normal": 0.10,
    "punch_finale": 0.14,
    "punch_half_frames": 12,
    "kill_ca_shift": 8,
    "skillshot_saturation": 1.35,
    "skillshot_contrast": 1.08,
    "skillshot_ca_window": (0.15, 0.20),
    "fade_in_seconds": 0.5,
    "fade_out_seconds": 1.0,
    "lut_dir": "luts",
    "luts": {"warm": "warm.cube",
             "greencut": "greencut.cube",
             "sun": "sun.cube"},
    "crf": 18,
    "preset": "medium",
    "parallel_workers": PARALLEL_WORKERS,
    "beat_snap_tolerance": 0.30,
    "game_audio_buildup_vol": 0.55,
    "game_audio_kill_vol": 1.15,
    "game_audio_normal_vol": 0.75,
    "game_volume": 0.90,
    "bgm_volume": 0.55,
    "ai_director": True,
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
    "bloom_opacity": 0.22,
    "zoom_breath_enabled": True,
    "shake_amplitude": 10.0,
    "shake_frequency": 100.0,
    "kill_flash_brightness": 0.45,
    "skillshot_overlay_alpha": 0.22,
    "critic_enabled": True,
    "critic_max_rounds": 1,
    "vlm_model": os.environ.get(
        "MONTAGE_VLM_MODEL", "ornith-1.5:9b"),
    "vlm_url": os.environ.get(
        "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434"),
    "vlm_timeout": _env_int("MONTAGE_VLM_TIMEOUT", 120),
    "use_janetto_refs": True,
    "ref_frames_per_shot": 3,
}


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


def extract_replay_events(replay_path=None, timeline_json=None):
    if timeline_json is None and replay_path:
        timeline_json = _parse_replay(replay_path)
    if not isinstance(timeline_json, dict) or not timeline_json:
        return []
    raw = timeline_json.get("frames") or timeline_json.get("events") or []
    if isinstance(raw, dict):
        raw = [raw]
    elif not isinstance(raw, (list, tuple)):
        return []
    events, kill_times = [], []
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
                ts = payload.get("gameTime")
            ts = _safe_float(ts)
            if ts is None or ts < 0:
                continue
            if ts > 1e6:
                ts = ts / 1000.0
            if ts > 86400.0:
                continue  # 単位誤認/壊れた時刻は捨てる
            kind = str(e.get("type") or e.get("EventName")
                       or "").upper()
            if "KILL" in kind:
                events.append({
                    "time": round(ts, 3), "type": "kill",
                    "killer": payload.get("killerId")
                    or payload.get("killer"),
                    "victim": payload.get("victimId")
                    or payload.get("victim"),
                    "assists": (payload.get(
                        "assistingParticipantIds")
                        if isinstance(payload.get(
                            "assistingParticipantIds"),
                            (list, tuple)) else []),
                    "position": payload.get("position"),
                    "multi_kill_count": 1, "skillshot": False})
                kill_times.append(ts)
            elif "SKILL_LEVEL_UP" in kind or "ABILITY" in kind:
                events.append({"time": round(ts, 3),
                               "type": "skill", "payload": payload})
            elif "ELITE_MONSTER" in kind or kind in (
                    "DRAGON", "BARON", "OBJECTIVE"):
                events.append({"time": round(ts, 3),
                               "type": "objective",
                               "position": payload.get("position")})
    by_time = sorted(kill_times)
    skill_times = sorted(
        e["time"] for e in events if e["type"] == "skill")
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


def _parse_replay(replay_path):
    try:
        import urllib.parse
        import urllib.request
        mid = urllib.parse.quote(Path(str(replay_path)).stem)
        with urllib.request.urlopen(
                f"http://127.0.0.1:8765/match/{mid}/timeline",
                timeout=5) as r:
            data = json.loads(r.read())
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["node", "rofl-parser/dist/cli.js",
             str(replay_path), "--json"],
            capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace")
        if proc.returncode == 0 and (proc.stdout or "").strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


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
    if skillshot:
        climax_slow = min(climax_slow, 0.42)
    slow_half = 0.4 if not skillshot else 0.55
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
        fast = 1.35 if (is_final or skillshot) else 1.20
        segments.append({
            "start": 0.0, "end": slow_start, "speed": fast})
    segments.append({
        "start": slow_start, "end": slow_end,
        "speed": round(climax_slow, 3)})
    if slow_end < dur:
        segments.append({
            "start": slow_end, "end": dur, "speed": 1.0})
    return {"segments": segments}


def plan_shots(events, music, cfg):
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
    shot_dur = max(0.1, _snap_duration(
        max(0.1, pre + post_cfg), beats))
    max_shots = max(1, int(duration // shot_dur))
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
        k["_score"] = score
    ranked = sorted(kills, key=lambda k: (-k["_score"], k["time"]))
    selected_kills = []
    for k in ranked:
        # スコア順に選ぶため、直前選択との差だけでは
        # 時刻が逆行した候補を全部落としてしまう (1件しか残らない)
        if any(abs(k["time"] - sel["time"]) < shot_dur * 0.8
               for sel in selected_kills):
            continue
        selected_kills.append(k)
        if len(selected_kills) >= max_shots:
            break
    if not selected_kills:
        selected_kills = kills[:max_shots]
    selected_kills.sort(key=lambda k: k["time"])
    shots, out_cursor = [], 0.0
    for i, k in enumerate(selected_kills):
        is_final = (i == len(selected_kills) - 1)
        if beats:
            out_cursor = max(out_cursor, _snap(
                out_cursor, beats, cfg["beat_snap_tolerance"]))
        start_src = max(0.0, k["time"] - pre)
        end_src = start_src + shot_dur
        shot_skillshot = bool(k.get("skillshot"))
        shots.append({
            "shot_id": f"shot-{i + 1:03d}",
            "events": [k],
            "start": start_src,
            "end": end_src,
            "anchor_time": k["time"],
            "kill_time": k["time"],
            "output_start": round(out_cursor, 3),
            "output_end": round(out_cursor + shot_dur, 3),
            "is_finale": is_final,
            "skillshot": shot_skillshot,
            "multi_kill_count": max(
                1, _safe_int(k.get("multi_kill_count"), 1)),
            "multi_kill": max(
                1, _safe_int(k.get("multi_kill_count"), 1)) >= 2,
            "camera": {"style": "push_in" if is_final
                       else "orbit"},
            "speed_ramp": _speed_ramp(
                shot_dur, pre, is_final,
                energy_curve=music.get("energy_curve"),
                shot_music_start=out_cursor,
                skillshot=shot_skillshot),
        })
        out_cursor += shot_dur
    return {"shots": shots,
            "music": {"start": _safe_float(music.get("start"), 0.0),
                      "end": _safe_float(
                          music.get("end"),
                          _safe_float(music.get("start"), 0.0)
                          + duration),
                      "duration": duration, "bpm": music.get("bpm"),
                      "beats": beats, "downbeats": downbeats,
                      "climax_t": climax},
            "config": cfg}


def solve_camera_for_shots(shot_plan, cfg):
    cfg = _sanitize_cfg(cfg)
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
    except Exception:
        cs = None
        has_solve_smooth = False
    try:
        from .camera_presets import (
            generate_preset_keys, apply_rate_limits,
            compute_velocity_profile)
        has_presets = True
    except Exception:
        has_presets = False
    preset_count = fallback_count = hermite_count = 0
    for idx, shot in enumerate(shot_plan["shots"]):
        is_first_shot = (idx == 0)
        ai_preset = shot.get("ai_camera_preset")
        if isinstance(ai_preset, str) and ai_preset and has_presets:
            try:
                kill_rel = max(0.1, shot["anchor_time"]
                               - shot["start"])
                total_dur = max(0.3, shot["end"] - shot["start"])
                keys = generate_preset_keys(
                    ai_preset,
                    kill_rel=kill_rel,
                    total_dur=total_dur,
                    fps=cfg["fps"],
                    dist_mult=_clamp(
                        shot.get("ai_camera_distance_mult"),
                        0.1, 10.0, 1.0),
                    is_first_shot=is_first_shot)
                keys = apply_rate_limits(keys)
                if not isinstance(keys, (list, tuple)) or not keys:
                    raise ValueError("preset keys empty")
                keys = list(keys)
                shot["camera"]["scene_keyframes"] = keys
                shot["camera"]["key_count"] = len(keys)
                shot["camera"]["solver"] = f"ai_preset:{ai_preset}"
                shot["camera"]["velocity_profile"] = \
                    compute_velocity_profile(keys)
                preset_count += 1
                continue
            except Exception as exc:
                _safe_print(f"[WARN] preset {ai_preset} failed "
                            f"({shot.get('shot_id')}): "
                            f"{type(exc).__name__}: {exc}")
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
                except Exception:
                    pass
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
                f"fallback={fallback_count} (total={total})")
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


def _probe_video_info(path):
    if not path:
        return None
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
    except Exception:
        # ffprobe 欠如/タイムアウト等。呼び出し側の既定値に倒す。
        return None
    try:
        data = json.loads(proc.stdout or "")
    except Exception:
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
            video = {
                "width": _w, "height": _h,
                "fps": _parse_fps(stream.get("r_frame_rate")),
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
    return {**video, "duration": duration, "audio": audio}


def _has_audio(path):
    info = _probe_video_info(path)
    return bool(info and info.get("audio"))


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


def _select_lut(shot, cfg):
    if not isinstance(shot, dict):
        shot = {}
    if not isinstance(cfg, dict):
        cfg = {}
    _ai_lut = shot.get("ai_lut")
    name = _ai_lut if isinstance(_ai_lut, str) and _ai_lut else (
        "sun" if shot.get("skillshot") else
        "warm" if shot.get("is_finale") else
        "greencut")
    luts = cfg.get("luts")
    fname = luts.get(name) if isinstance(luts, dict) else None
    if not fname or not isinstance(fname, (str, os.PathLike)):
        return None
    lut_dir = cfg.get("lut_dir", "luts")
    if not isinstance(lut_dir, (str, os.PathLike)) or not lut_dir:
        lut_dir = "luts"
    try:
        p = Path(lut_dir) / fname
        if "'" in str(p) or "\x00" in str(p):
            return None
        return str(p) if p.is_file() else None
    except (OSError, ValueError):
        return None


def _prepare_shot_timing(shot, source_duration, cfg):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    source_duration = max(
        0.0, _safe_float(source_duration, 0.0))
    ss = min(86400.0, _safe_float(shot.get("start"), 0.0))
    to = _safe_float(shot.get("end"), ss)
    anchor = _safe_float(shot.get("anchor_time"), ss)
    pad_before = 0.0
    if ss < 0:
        pad_before = min(-ss, cfg["pre_roll_freeze_max"])
        ss = 0.0
    dur = min(600.0, to - ss)
    if dur <= 0:
        dur = cfg["min_shot_seconds"]
        if source_duration > 0:
            dur = min(dur, source_duration)
    if source_duration > 0 and ss >= source_duration:
        # 開始位置が素材の終端以降: 最後の少し手前から拾う
        ss = max(0.0, source_duration - max(0.3, dur))
        pad_before = 0.0
    if source_duration > 0 and ss + dur > source_duration:
        dur = max(0.3, source_duration - ss)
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
    u_pre = f"clip(in/{kill_f},0,1)"
    buildup = (f"1.0+({z_base - 1.0:.4f})*"
               f"({u_pre}*{u_pre})")
    punch_half = max(1, int(cfg.get("punch_half_frames", 12)))
    punch_expr = (f"{punch:.4f}*"
                  f"clip(1-abs(in-{kill_f})/{punch_half},0,1)")
    u_post = f"clip((in-{kill_f})/{post_f},0,1)"
    post = (f"({z_settle - z_base:.4f})*"
            f"({u_post}*{u_post}*(3-2*{u_post}))")
    return f"{buildup}+{punch_expr}+{post}"


def _build_lut_curves(lut_name):
    if lut_name == "warm":
        return ("curves="
                "r='0/0 0.4/0.45 0.8/0.88 1/1':"
                "g='0/0 0.4/0.42 0.8/0.85 1/1':"
                "b='0/0 0.4/0.35 0.8/0.75 1/0.95'")
    if lut_name == "greencut":
        return ("curves="
                "r='0/0 0.3/0.28 0.7/0.82 1/1':"
                "g='0/0 0.3/0.38 0.7/0.72 1/1':"
                "b='0/0 0.3/0.22 0.7/0.62 1/0.90'")
    if lut_name == "sun":
        return ("curves="
                "r='0/0 0.4/0.50 0.8/0.92 1/1':"
                "g='0/0 0.4/0.50 0.8/0.90 1/1':"
                "b='0/0 0.4/0.48 0.8/0.85 1/0.95'")
    return None


def _beat_params(beat_times):
    empty = {"period": None, "first": None,
             "brightness_expr": None, "ca_expr": None,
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
    brightness = (
        f"if(lt(t,{first:.3f}),0,"
        f"if(lt(mod(t-{first:.3f},{period:.3f}),0.06),0.03,0))")
    ca = (
        f"if(lt(t,{first:.3f}),0,"
        f"if(lt(mod(t-{first:.3f},{period:.3f}),0.04),1,0))")
    breath = (
        f"if(lt(in_time,{first:.3f}),1.0,"
        f"if(lt(mod(in_time-{first:.3f},{period:.3f}),0.06),"
        f"1.008,1.0))")
    return {
        "period": period, "first": first,
        "brightness_expr": brightness,
        "ca_expr": ca,
        "zoom_breath_expr": breath,
    }


def _grade_final_video(in_video, out_video, cfg, beat_times,
                        fps, progress=print):
    cfg = _sanitize_cfg(cfg)
    progress = _wrap_progress(progress)
    fps = int(_clamp(fps, 1, 240, cfg["fps"]))
    w, h = cfg["resolution"]
    bp = _beat_params(beat_times or [])
    filters = []
    cur = "[0:v]"
    if cfg.get("bloom_enabled", True):
        sigma = cfg.get("bloom_sigma", 18)
        opacity = cfg.get("bloom_opacity", 0.22)
        filters.append(f"{cur}split[base][bl_src]")
        filters.append(f"[bl_src]gblur=sigma={sigma}[bl_blur]")
        filters.append(
            f"[base][bl_blur]blend=all_mode=screen:"
            f"all_opacity={opacity}[p1]")
        cur = "[p1]"
    if bp["brightness_expr"]:
        filters.append(
            f"{cur}eq=brightness='{bp['brightness_expr']}':"
            f"eval=frame,"
            f"rgbashift=rh=1:bh=-1:"
            f"enable='{bp['ca_expr']}'[p2]")
        cur = "[p2]"
    if bp["zoom_breath_expr"] and cfg.get(
            "zoom_breath_enabled", True):
        filters.append(
            f"{cur}zoompan=z='{bp['zoom_breath_expr']}':d=1:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"s={w}x{h}:fps={fps}[p3]")
        cur = "[p3]"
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
        except Exception:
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
            cmd += ["-c:v", "libx264", "-crf", str(cfg["crf"]),
                    "-preset", cfg["preset"], "-pix_fmt", "yuv420p",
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
        except Exception:
            shutil.copyfile(str(in_video), str(out_video))
        return
    progress(
        f"  [GRADE] bloom={cfg.get('bloom_enabled', True)}, "
        f"pulse={bool(bp['brightness_expr'])}, "
        f"breath={bool(bp['zoom_breath_expr'])}, "
        f"period={bp['period']}")


def _render_shot_base(shot, source_video, cfg, out_path,
                      fps, source_duration, has_audio):
    cfg = _sanitize_cfg(cfg)
    if not isinstance(shot, dict):
        shot = {}
    fps = int(_clamp(fps, 1, 240, cfg["fps"]))
    w, h = cfg["resolution"]
    bar = cfg["cinema_bar_fraction"]
    ss, dur, kill_rel, pad_before, total_dur = \
        _prepare_shot_timing(shot, source_duration, cfg)
    filters = []
    if pad_before > 0.1:
        filters.append(
            f"tpad=start_duration={pad_before:.3f}:"
            "start_mode=clone")
    filters += [
        f"scale={w}:{h}:force_original_aspect_ratio=decrease"
        ":force_divisible_by=2",
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
    ]
    _ai_lut = shot.get("ai_lut")
    lut_name = (_ai_lut if isinstance(_ai_lut, str) and _ai_lut
                else ("sun" if shot.get("skillshot") else
                      "warm" if shot.get("is_finale") else
                      "greencut"))
    lut = _select_lut(shot, cfg)
    if lut:
        filters.append(
            f"lut3d=file={_escape_filter_path(lut)}"
            f":interp=tetrahedral")
        curves = _build_lut_curves(lut_name)
        if curves:
            filters.append(curves)
    filters.append(f"fps={fps}")
    z_expr = _build_zoom_expr(shot, kill_rel, total_dur, fps, cfg)
    kf_a = max(0.0, kill_rel - KILL_FLASH_SECONDS / 2)
    kf_b = kill_rel + KILL_FLASH_SECONDS / 2
    shake_scale = _clamp(shot.get("ai_shake"), 0.0, 10.0, 1.0)
    shake_amp = min(80.0, cfg.get("shake_amplitude", 10.0)
                    * shake_scale)
    shake_freq = _clamp(
        cfg.get("shake_frequency"), 0.0, 1000.0, 100.0)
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
        shake_x = "0"
        shake_y = "0"
    x_expr = f"iw/2-(iw/zoom/2)+({shake_x})"
    y_expr = f"ih/2-(ih/zoom/2)+({shake_y})"
    filters.append(
        f"zoompan=z='{z_expr}':d=1:"
        f"x='{x_expr}':y='{y_expr}':"
        f"s={w}x{h}:fps={fps}")
    is_skill = shot.get("skillshot")
    kfb = _clamp(
        shot.get("ai_flash_brightness"), -1.0, 1.0,
        cfg.get("kill_flash_brightness", 0.45))
    bright_terms = ["0.5*between(t,0,0.04)"]
    bright_terms.append(
        f"{kfb}*between(t,{kf_a:.3f},{kf_b:.3f})")
    if is_skill:
        if kill_rel > 0.5:
            ant_a = kill_rel - 0.4
            ant_b = kill_rel - 0.15
            bright_terms.append(
                f"-0.12*between(t,{ant_a:.3f},{ant_b:.3f})")
        sec_a = kill_rel + 0.10
        sec_b = kill_rel + 0.18
        bright_terms.append(
            f"0.20*between(t,{sec_a:.3f},{sec_b:.3f})")
    bright_expr = "+".join(bright_terms)
    eq_parts = [f"brightness='{bright_expr}'"]
    if is_skill:
        sat_val = _clamp(
            shot.get("ai_saturation"), 0.0, 3.0,
            cfg.get("skillshot_saturation", 1.35))
        sat_expr = (
            f"if(lt(t,{kill_rel - 0.05:.3f}),0.75,"
            f"{sat_val:.3f})")
        eq_parts.append(f"saturation='{sat_expr}'")
        contrast_val = _clamp(
            shot.get("ai_contrast"), 0.0, 3.0,
            cfg.get("skillshot_contrast", 1.08))
        eq_parts.append(f"contrast={contrast_val}")
    filters.append(f"eq={':'.join(eq_parts)}:eval=frame")
    ca = cfg["kill_ca_shift"]
    if is_skill:
        ss_a = max(0.0, kill_rel
                   - cfg["skillshot_ca_window"][0] - 0.10)
        ss_b = kill_rel + cfg["skillshot_ca_window"][1] + 0.10
        skill_val = ca + 6
        # rgbashift の rh/bh は int オプションで式を受け付けない
        # (式を渡すと ffmpeg が即エラー)。enable で時間窓を切り替える。
        filters.append(
            f"rgbashift=rh=2:bh=-2:"
            f"enable='not(between(t,{ss_a:.3f},{ss_b:.3f}))'")
        filters.append(
            f"rgbashift=rh={skill_val}:bh=-{skill_val}:"
            f"enable='between(t,{ss_a:.3f},{ss_b:.3f})*"
            f"not(between(t,{kf_a:.3f},{kf_b:.3f}))'")
        filters.append(
            f"rgbashift=rh={ca}:bh=-{ca}:"
            f"enable='between(t,{kf_a:.3f},{kf_b:.3f})'")
        color_map = cfg.get("skillshot_colors")
        if not isinstance(color_map, dict):
            color_map = {}
        _color_key = shot.get("ai_skillshot_color", "gold")
        if not isinstance(_color_key, str):
            _color_key = "gold"
        color_hex = color_map.get(
            _color_key, color_map.get("gold", "0xFFD700"))
        if not isinstance(color_hex, str) or not re.fullmatch(
                r"(0x[0-9A-Fa-f]{6}|[A-Za-z]+)", color_hex):
            color_hex = "0xFFD700"
        overlay_a = _clamp(
            cfg.get("skillshot_overlay_alpha"), 0.0, 1.0, 0.22)
        filters.append(
            f"drawbox=x=0:y=0:w=iw:h=ih:"
            f"color={color_hex}@{overlay_a}:t=fill:"
            f"enable='between(t,{kf_a:.3f},{kf_b:.3f})'")
    else:
        filters.append(
            f"rgbashift=rh=2:bh=-2:"
            f"enable='not(between(t,{kf_a:.3f},{kf_b:.3f}))'")
        filters.append(
            f"rgbashift=rh={ca}:bh=-{ca}:"
            f"enable='between(t,{kf_a:.3f},{kf_b:.3f})'")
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
    text = shot.get("ai_text")
    if text is not None and not isinstance(text, str):
        text = str(text)
    mk_count = max(1, _safe_int(shot.get("multi_kill_count"), 1))
    if not text and shot.get("multi_kill") and mk_count >= 2:
        text = f"{mk_count} KILL"
    if text:
        safe = _escape_drawtext(text)
        filters.append(
            f"drawtext=text='{safe}':expansion=none"
            f"{_drawtext_font_arg()}:"
            f"fontcolor=white:fontsize=96:"
            f"x=(w-text_w)/2:y=h*0.14:"
            f"shadowcolor=black:shadowx=4:shadowy=4:"
            f"enable='between(t,{kf_a:.3f},"
            f"{kf_b + 0.8:.3f})'")
    if is_skill and not shot.get("ai_text"):
        filters.append(
            f"drawtext=text='SKILLSHOT':expansion=none"
            f"{_drawtext_font_arg()}:"
            f"fontcolor=0xFFD700:fontsize=72:"
            f"x=(w-text_w)/2:y=h*0.80:"
            f"shadowcolor=black:shadowx=3:shadowy=3:"
            f"enable='between(t,{kf_a:.3f},"
            f"{kf_b + 0.8:.3f})'")
    filters.append("format=yuv420p")
    vf = ",".join(filters)
    cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
           "-accurate_seek",
           "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}",
           "-i", str(source_video)]
    if has_audio:
        g_b = cfg["game_audio_buildup_vol"]
        g_k = cfg["game_audio_kill_vol"]
        g_n = cfg["game_audio_normal_vol"]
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
            f"volume='if(between(t,{kf_a:.3f},{kf_b:.3f}),"
            f"{g_k},{g_b if pad_before <= 0 else g_n})'"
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
    cmd += ["-vf", vf] + audio_args + [
        "-c:v", "libx264", "-crf", str(cfg["crf"]),
        "-preset", cfg["preset"], str(out_path)]
    _run(cmd)


def _apply_speed_ramp_per_segment(in_path, out_path, ramp, fps,
                                   has_audio, target_dur=None):
    fps = int(_clamp(fps, 1, 240, FPS))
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
            speed = _clamp(seg.get("speed"), 0.05, 16.0, 1.0)
            if end is None or end - start < 0.01:
                continue
            segs.append({"start": start, "end": end,
                         "speed": speed})
    segs = segs[:64]
    _in_info = _probe_video_info(in_path)
    _in_dur = _in_info["duration"] if _in_info else 0.0
    if _in_dur > 0:
        segs = [
            {"start": seg["start"],
             "end": min(seg["end"], _in_dur + 0.05),
             "speed": seg["speed"]}
            for seg in segs if seg["start"] < _in_dur]
        segs = [seg for seg in segs
                if seg["end"] - seg["start"] >= 0.01]
    if not segs or all(abs(s["speed"] - 1.0) < 0.01
                       for s in segs):
        if _is_same_path(in_path, out_path):
            return
        try:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(in_path),
                  "-map", "0:v:0", "-map", "0:a?",
                  "-c", "copy", str(out_path)])
        except Exception:
            shutil.copyfile(str(in_path), str(out_path))
        return
    target_dur = _safe_float(target_dur)
    if target_dur and target_dur > 0:
        total_out = sum(
            (s["end"] - s["start"]) / max(0.05, s["speed"])
            for s in segs)
        if total_out > 0 and abs(total_out - target_dur) > 0.01:
            factor = total_out / target_dur
            segs = [
                {"start": s["start"], "end": s["end"],
                 "speed": round(
                     max(0.3, min(2.5, s["speed"] * factor)), 3)}
                for s in segs]
    parts = []
    for i, seg in enumerate(segs):
        speed = max(0.05, seg["speed"])
        parts.append(
            f"[0:v]trim=start={seg['start']:.3f}:"
            f"end={seg['end']:.3f},"
            # STARTPTS を引かないと絶対PTSが残り、concat後の
            # fps フィルタが隙間を複製フレームで埋めて尺が膨らむ
            f"setpts=(PTS-STARTPTS)/{speed:.4f}[v{i}]")
        if has_audio:
            atempo = _atempo_chain(speed)
            parts.append(
                f"[0:a]atrim=start={seg['start']:.3f}:"
                f"end={seg['end']:.3f},"
                f"asetpts=PTS-STARTPTS,{atempo}[a{i}]")
    v_in = "".join(f"[v{i}]" for i in range(len(segs)))
    parts.append(
        f"{v_in}concat=n={len(segs)}:v=1:a=0,"
        f"fps={fps},format=yuv420p[vout]")
    if has_audio:
        a_in = "".join(f"[a{i}]" for i in range(len(segs)))
        parts.append(
            f"{a_in}concat=n={len(segs)}:v=0:a=1[aout]")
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
                       "-c:v", "libx264", "-crf", "18",
                       "-preset", "medium",
                       "-c:a", "aac", "-b:a", "192k",
                       str(dest)]
            else:
                cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                       "-i", str(in_path), *fc_args,
                       "-map", "[vout]",
                       "-c:v", "libx264", "-crf", "18",
                       "-preset", "medium", "-an",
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


def _xfade_chain(clips_and_durations, out_path, fade_duration,
                 transition="fade", fade_in=0.5, fade_out=1.0,
                 has_audio=False):
    clips = []
    if isinstance(clips_and_durations, (list, tuple)):
        for item in clips_and_durations:
            try:
                path, dur = item
            except (TypeError, ValueError):
                continue
            if path:
                clips.append(
                    (path, max(0.1, min(600.0,
                                        _safe_float(dur, 0.1)))))
    if not clips:
        raise ValueError("結合するクリップがありません")
    clips_and_durations = clips
    fade_duration = _clamp(fade_duration, 0.0, 5.0, XFADE_DURATION)
    fade_in = _clamp(fade_in, 0.0, 10.0, 0.5)
    fade_out = _clamp(fade_out, 0.0, 10.0, 1.0)
    if len(clips_and_durations) == 1:
        path, dur = clips_and_durations[0]
        fo_st = max(0.5, dur - fade_out)
        vf = ("scale=trunc(iw/2)*2:trunc(ih/2)*2,"
              f"fade=t=in:st=0:d={fade_in:.3f},"
              f"fade=t=out:st={fo_st:.3f}:d={fade_out:.3f}")
        if has_audio:
            af = (f"afade=t=in:st=0:d={fade_in:.3f},"
                  f"afade=t=out:st={fo_st:.3f}:d={fade_out:.3f}")
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   "-i", str(path), "-vf", vf, "-af", af,
                   "-c:v", "libx264", "-crf", "18",
                   "-preset", "medium",
                   "-c:a", "aac", "-b:a", "192k",
                   "-pix_fmt", "yuv420p", str(out_path)]
        else:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   "-i", str(path), "-vf", vf,
                   "-c:v", "libx264", "-crf", "18",
                   "-preset", "medium", "-an",
                   "-pix_fmt", "yuv420p", str(out_path)]
        _run(cmd)
        return
    inputs = []
    for path, _ in clips_and_durations:
        inputs += ["-i", str(path)]
    # xfade は解像度/fps/timebase/形式が全入力で一致しないと
    # 即エラーになるため、先頭クリップ基準に正規化する
    _first = _probe_video_info(clips_and_durations[0][0])
    _nw = _nh = _nfps = None
    if _first and _first.get("width") and _first.get("height"):
        _nw = max(16, int(_first["width"]) // 2 * 2)
        _nh = max(16, int(_first["height"]) // 2 * 2)
        _nfps = _clamp(_first.get("fps"), 1, 240, FPS)
    shortest = min(d for _, d in clips_and_durations)
    fade = max(0.01, min(fade_duration, shortest * 0.4))
    n = len(clips_and_durations)
    vparts = []
    if _nw:
        for i in range(n):
            vparts.append(
                f"[{i}:v]scale={_nw}:{_nh}:"
                "force_original_aspect_ratio=decrease"
                ":force_divisible_by=2,"
                f"pad={_nw}:{_nh}:(ow-iw)/2:(oh-ih)/2,"
                f"fps={_nfps:.3f},format=yuv420p,"
                f"settb=AVTB[vin{i}]")
        prev = "[vin0]"
    else:
        prev = "[0:v]"
    cumulative = clips_and_durations[0][1]
    for i in range(1, n):
        offset = max(0.0, cumulative - fade)
        out_label = f"[vx{i}]" if i < n - 1 else "[vx]"
        is_last_pair = (i == n - 1)
        trans = ("fadeblack"
                 if is_last_pair and transition == "dip_finale"
                 else "fade")
        _src = f"[vin{i}]" if _nw else f"[{i}:v]"
        vparts.append(
            f"{prev}{_src}xfade=transition={trans}:"
            f"duration={fade:.3f}:offset={offset:.3f}"
            f"{out_label}")
        prev = out_label
        cumulative = cumulative + clips_and_durations[i][1] - fade
    total_dur = cumulative
    fo_st = max(fade_in, total_dur - fade_out)
    vparts.append(
        f"[vx]fade=t=in:st=0:d={fade_in:.3f},"
        f"fade=t=out:st={fo_st:.3f}:d={fade_out:.3f}[vf]")
    aparts = []
    if has_audio:
        for i, (_, dur) in enumerate(clips_and_durations):
            _anorm = ("aresample=48000,"
                      "aformat=sample_fmts=fltp:"
                      "channel_layouts=stereo,")
            if i < n - 1:
                trim_dur = max(0.1, dur - fade)
                aparts.append(
                    f"[{i}:a]{_anorm}atrim=0:{trim_dur:.3f},"
                    f"asetpts=PTS-STARTPTS[a{i}]")
            else:
                aparts.append(
                    f"[{i}:a]{_anorm}asetpts=PTS-STARTPTS[a{i}]")
        a_in = "".join(f"[a{i}]" for i in range(n))
        aparts.append(f"{a_in}concat=n={n}:v=0:a=1[aout]")
    fc = ";".join(vparts + aparts)
    with _fc_args(fc) as fc_args:
        if has_audio:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args,
                   "-map", "[vf]", "-map", "[aout]",
                   "-c:v", "libx264", "-crf", "18",
                   "-preset", "medium",
                   "-c:a", "aac", "-b:a", "192k",
                   "-pix_fmt", "yuv420p", str(out_path)]
        else:
            cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
                   *inputs, *fc_args,
                   "-map", "[vf]",
                   "-c:v", "libx264", "-crf", "18",
                   "-preset", "medium", "-an",
                   "-pix_fmt", "yuv420p", str(out_path)]
        _run(cmd)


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
        "-c:v", "libx264", "-crf", "18", "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest", str(out_path),
    ])


def _render_one_shot_worker(shot, idx, source_video, cfg,
                            tmp_dir, fps, source_duration,
                            has_audio):
    try:
        if not isinstance(shot, dict):
            shot = {}
        tmp_dir = Path(tmp_dir)
        if shot.get("skip_render"):
            return (idx, None, 0.0, has_audio,
                    f"skipped: {shot.get('skip_reason', 'unknown')}")
        base = tmp_dir / f"base-{idx:03d}.mp4"
        ramped = tmp_dir / f"shot-{idx:03d}.mp4"
        _render_shot_base(shot, source_video, cfg, base, fps,
                          source_duration, has_audio)
        target_dur = (_safe_float(shot.get("output_end"), 0.0)
                      - _safe_float(shot.get("output_start"), 0.0))
        _apply_speed_ramp_per_segment(
            base, ramped, shot.get("speed_ramp") or {}, fps,
            has_audio, target_dur=target_dur)
        info = _probe_video_info(ramped)
        dur_s = info["duration"] if info else 0.0
        return idx, ramped, max(0.3, dur_s), has_audio, None
    except Exception as exc:
        import traceback
        return (idx, None, 0.0, has_audio,
                f"{type(exc).__name__}: {exc}\n"
                f"{traceback.format_exc()[-400:]}")


def _mix_bgm_with_game_audio(video_with_game, audio_file,
                              out_mp4, cfg, music, progress=print):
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
    fo_st = max(0.5, m_dur - 1.0)
    # 元映像に音声が無い場合 [0:a] 参照で落ちるため分岐する
    # (録画に音声が無い/placeholderのみ等)。
    game_has_audio = _has_audio(video_with_game)
    _anorm = ("aresample=48000,"
              "aformat=sample_fmts=fltp:channel_layouts=stereo")
    if game_has_audio:
        fc = (
            f"[1:a]atrim=start={m_start:.3f}:"
            f"duration={m_dur:.3f},"
            f"asetpts=PTS-STARTPTS,{_anorm},"
            f"afade=t=in:st=0:d=0.5,"
            f"afade=t=out:st={fo_st:.3f}:d=1.0,"
            f"volume={bgm_vol}[bgm];"
            f"[0:a]{_anorm},volume={game_vol}[game];"
            f"[bgm][game]amix=inputs=2:duration=shortest:"
            f"dropout_transition=2[aout]"
        )
    else:
        fc = (
            f"[1:a]atrim=start={m_start:.3f}:"
            f"duration={m_dur:.3f},"
            f"asetpts=PTS-STARTPTS,{_anorm},"
            f"afade=t=in:st=0:d=0.5,"
            f"afade=t=out:st={fo_st:.3f}:d=1.0,"
            f"volume={bgm_vol}[aout]"
        )
    out_path = Path(str(out_mp4)) if out_mp4 else Path(
        "montage.mp4")
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # ffmpeg 側のエラー/代替名リトライに任せる

    def _attempt(dest):
        with _fc_args(fc) as fc_args:
            _run([FFMPEG, "-y", "-hide_banner", "-nostats",
                  "-i", str(video_with_game),
                  "-i", str(audio_file), *fc_args,
                  "-map", "0:v:0", "-map", "[aout]",
                  "-c:v", "copy",
                  "-c:a", "aac", "-b:a", "192k",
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
        return str(out_path)
    except Exception as exc:
        if "空でした" in str(exc):
            progress(
                f"  [WARN] BGMミックス結果が空のため"
                f"映像のみ保存: {exc}")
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
            except Exception:
                continue
        # BGMミックス自体が失敗しても映像だけは残す
        progress(f"  [WARN] BGMミックス失敗、映像のみ保存: {exc}")
        try:
            return _copy_video_only()
        except OSError as copy_exc:
            raise RuntimeError(
                f"出力先 {out_path} に保存できません: "
                f"{copy_exc}") from None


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
    progress(f"  source: {source_dur:.1f}s, "
             f"{len(shots)} shots, audio="
             f"{'yes' if has_audio else 'no'}")
    # critic 無効/0ラウンドでは批評も再レンダリングもしない
    max_rounds = (int(cfg.get("critic_max_rounds", 1))
                  if cfg.get("critic_enabled") else 0)
    try:
        _tmp_ctx = tempfile.TemporaryDirectory(
            prefix="montage-", ignore_cleanup_errors=True)
    except TypeError:  # Python 3.9 以前
        _tmp_ctx = tempfile.TemporaryDirectory(prefix="montage-")
    with _tmp_ctx as tmp:
        tmp = Path(tmp)
        final_path = out_mp4
        for round_idx in range(max_rounds + 1):
            progress(
                f"  [RENDER] round {round_idx + 1}/"
                f"{max_rounds + 1}")
            rendered_by_idx = {}
            workers = max(
                1, min(16, int(cfg.get("parallel_workers", 1))))
            if shots:
                workers = min(workers, len(shots))
            with ThreadPoolExecutor(
                    max_workers=workers) as ex:
                futures = {
                    ex.submit(
                        _render_one_shot_worker,
                        shot, i, source_video, cfg, tmp,
                        fps, source_dur, has_audio): i
                    for i, shot in enumerate(shots)}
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
                        placeholder = (
                            tmp / f"shot-{idx:03d}-"
                                   f"placeholder.mp4")
                        try:
                            _generate_placeholder_shot(
                                shots[idx], cfg, placeholder)
                            ph_dur = max(
                                0.3,
                                _safe_float(
                                    shots[idx].get("output_end"),
                                    0.0)
                                - _safe_float(
                                    shots[idx].get(
                                        "output_start"), 0.0))
                            rendered_by_idx[idx] = (
                                placeholder, ph_dur)
                            progress(
                                f"  shot {idx + 1}: "
                                f"placeholder ({ph_dur:.2f}s)")
                        except Exception as pe:
                            progress(
                                f"  shot {idx + 1}: "
                                f"placeholder FAILED: {pe}")
                    else:
                        rendered_by_idx[idx] = (path, dur_s)
                        progress(
                            f"  shot {idx + 1}/{len(shots)} "
                            f"({dur_s:.2f}s)")
            rendered = [
                rendered_by_idx[i] for i in range(len(shots))
                if i in rendered_by_idx]
            if not rendered:
                raise RuntimeError("全ショットが失敗しました。")
            video_only = tmp / f"video_only_r{round_idx}.mp4"
            progress("  xfade transitions + fades...")
            _xfade_chain(
                rendered, video_only, XFADE_DURATION,
                transition="dip_finale",
                fade_in=cfg["fade_in_seconds"],
                fade_out=cfg["fade_out_seconds"],
                has_audio=has_audio)
            graded = tmp / f"video_graded_r{round_idx}.mp4"
            progress("  applying post-xfade grading...")
            _grade_final_video(
                video_only, graded, cfg,
                beat_times=music.get("beats") or [],
                fps=fps, progress=progress)
            round_out = (
                out_mp4 if round_idx == max_rounds
                else str(tmp / f"critic_r{round_idx}.mp4"))
            if audio_file:
                progress("  mixing BGM + game audio...")
                # ロック時の代替保存先を最終パスとして受け取る
                final_path = _mix_bgm_with_game_audio(
                    graded, audio_file, round_out, cfg, music,
                    progress=progress)
            else:
                if not _is_same_path(graded, round_out):
                    shutil.copyfile(str(graded), round_out)
                final_path = round_out
            if round_idx >= max_rounds:
                break
            progress("  [CRITIC] evaluating rendered video...")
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
                new_shots, changed = shots, 0
            shots = new_shots
            if changed == 0:
                progress("  [CRITIC] no shots boosted")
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
                        cached.get("schema") == "MUSIC_ANALYSIS_V1":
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
            except Exception:
                pass
    except Exception:
        cache_file = None
    result = None
    try:
        from .beat_this_env import analyze_via_worker, status
        _status = status()
        if isinstance(_status, dict) and \
                _status.get("state") == "ready":
            beats, downbeats, _ = analyze_via_worker(audio_file)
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
    except Exception:
        pass
    if result is None:
        total = _audio_duration(audio_file)
        energy = _energy_curve(audio_file, total)
        bpm = _estimate_bpm(energy)
        period = 60.0 / max(bpm, 60.0)
        beats, t = [], 0.0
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
    if cache_file is not None:
        try:
            # 並行実行でキャッシュが壊れないよう原子的に書く
            _tmp_cache = cache_file.with_name(
                f"{cache_file.name}.{os.getpid()}.tmp")
            _tmp_cache.write_text(
                json.dumps({"schema": "MUSIC_ANALYSIS_V1",
                            "data": result},
                           ensure_ascii=False),
                encoding="utf-8")
            os.replace(_tmp_cache, cache_file)
        except Exception:
            pass
    return result


def _audio_duration(audio_file):
    try:
        p = subprocess.run(
            [FFPROBE, "-v", "quiet", "-show_entries",
             "format=duration", "-of", "csv=p=0",
             str(audio_file)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
    except Exception:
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
    except Exception:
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


def one_click_pipeline(replay_path=None, recording_path=None,
                       audio_file=None, out_mp4=None,
                       config=None, progress=None,
                       on_plan=None):
    cfg = _sanitize_cfg(config)
    progress = _wrap_progress(progress)

    def _is_file(p):
        if not p or not isinstance(p, (str, os.PathLike)):
            return False
        try:
            return Path(p).is_file()
        except (OSError, ValueError):
            return False

    if not _is_file(audio_file):
        raise FileNotFoundError(
            f"Music file not found: {audio_file}")
    audio_file = str(audio_file)
    source_video = recording_path or replay_path
    if not _is_file(source_video):
        raise FileNotFoundError(
            "Neither recording nor replay file exists")
    source_video = str(source_video)
    if isinstance(replay_path, (str, os.PathLike)):
        replay_path = str(replay_path)
    else:
        replay_path = None
    if not out_mp4 or not isinstance(out_mp4, (str, os.PathLike)):
        out_mp4 = str(Path.cwd() / "montage.mp4")
        progress(f"  [WARN] 出力先未指定のため {out_mp4} に保存")
    out_mp4 = str(out_mp4)
    if not shutil.which(FFMPEG):
        progress(
            "  [WARN] ffmpeg が PATH に見つかりません。"
            "レンダリングに失敗する可能性があります")
    timings = {}
    t0 = time.monotonic()
    progress("Checking music duration...")
    cfg, adapt_info = _adapt_for_short_music(
        audio_file, cfg, progress)
    timings["adapt"] = round(time.monotonic() - t0, 2)
    t1 = time.monotonic()
    progress("Analyzing music...")
    analysis = analyze_music(audio_file)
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
    t1 = time.monotonic()
    progress("Extracting replay events...")
    try:
        events = extract_replay_events(replay_path)
    except Exception as exc:
        progress(f"  [WARN] replay parse failed: {exc}")
        events = []
    if not isinstance(events, list):
        events = []
    events = [e for e in events if isinstance(e, dict)]
    timings["replay_parse"] = round(
        time.monotonic() - t1, 2)
    kills = [e for e in events if e.get("type") == "kill"]
    skills = [e for e in kills if e.get("skillshot")]
    progress(f"  {len(kills)} kills, "
             f"{len(skills)} skillshots")
    t1 = time.monotonic()
    progress("Selecting music segment...")
    segment = select_music_segment(
        analysis, cfg["target_duration_seconds"],
        cfg["climax_position"])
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
    shot_plan = plan_shots(events, segment, cfg)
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
    progress(
        f"  [CFG] ai_director={cfg.get('ai_director')}, "
        f"env={os.environ.get('MONTAGE_AI_DIRECTOR', '1')}, "
        f"model={os.environ.get('MONTAGE_AI_MODEL', 'qwen3:4b')}")
    t1 = time.monotonic()
    progress("AI director judgment...")
    _rule_music = shot_plan.get("music")
    try:
        from .ai_director import apply_ai_director
        _ai_plan = apply_ai_director(shot_plan, cfg, progress)
        _ai_shots = (_ai_plan.get("shots")
                     if isinstance(_ai_plan, dict) else None)
        if isinstance(_ai_shots, list) and _ai_shots and all(
                isinstance(sh, dict) for sh in _ai_shots):
            shot_plan = _ai_plan
            # AI側が music を落とすとBGMが0.1秒に切れるため復元
            if not isinstance(shot_plan.get("music"), dict) \
                    or not shot_plan.get("music"):
                shot_plan["music"] = _rule_music
        else:
            progress("  [WARN] AI director returned no plan, "
                     "keeping rule-based plan")
    except Exception as exc:
        # Ollama停止/モデル欠如でもルールベースで続行する
        progress(f"  [WARN] AI director skipped: "
                 f"{type(exc).__name__}: {exc}")
    timings["ai_director"] = round(
        time.monotonic() - t1, 2)
    ai_info = shot_plan.get("ai_director")
    if not isinstance(ai_info, dict):
        ai_info = {}
    progress(
        f"  [AI] final: enabled={ai_info.get('enabled')}, "
        f"model={ai_info.get('model')}, "
        f"applied={ai_info.get('applied_fields', 0)}, "
        f"error={ai_info.get('error', '')}")
    t1 = time.monotonic()
    progress("Solving camera keyframes...")
    try:
        _cam_plan = solve_camera_for_shots(shot_plan, cfg)
        if isinstance(_cam_plan, dict):
            shot_plan = _cam_plan
    except Exception as exc:
        progress(f"  [WARN] camera solve skipped: {exc}")
    timings["camera_solve"] = round(
        time.monotonic() - t1, 2)
    if on_plan is not None:
        try:
            on_plan(shot_plan)
        except Exception:
            pass
    t1 = time.monotonic()
    progress("Rendering final MP4...")
    final = render_final_mp4(
        shot_plan, source_video, audio_file,
        out_mp4, cfg, progress)
    timings["render"] = round(
        time.monotonic() - t1, 2)
    timings["total"] = round(
        time.monotonic() - t0, 2)
    progress(f"  Timings: {timings}")
    return {
        "output": final,
        "shots": shot_plan.get("shots") or [],
        "music": shot_plan.get("music") or {},
        "analysis": analysis,
        "events": events,
        "ai_director": shot_plan.get("ai_director"),
        "adaptation": adapt_info,
        "timings": timings,
    }


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        description="One-click montage: replay/recording + music -> MP4")
    ap.add_argument("--replay")
    ap.add_argument("--recording")
    ap.add_argument("--music", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args(argv)
    try:
        result = one_click_pipeline(
            replay_path=args.replay,
            recording_path=args.recording,
            audio_file=args.music,
            out_mp4=args.output)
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