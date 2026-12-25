"""fix164: effect-peak emphasis (skill/skin VFX).

Premise (Aimin, 2026-12-22): the program only MEASURES and
EXECUTES; every presentation judgment is the local AI's.
This module measures where a shot's picture suddenly flashes
(skill/skin effect peak candidates), hands the candidates plus
before/peak/after frames to the vision AI, and executes the
AI's chosen emphasis as a short time-window colour/light lift
in the existing shot render.  The program never chooses a
peak, an emphasis, a strength, or a timing; it only applies
safety caps.  ``peak_id=None`` (no emphasis) is a valid AI
judgment.  If the AI judgment itself fails, the shot gets no
emphasis and the failure is recorded explicitly in
direction.json -- never a silent rule fallback.  The main
AI-required rule (director/critic cannot run = no clip) is
unchanged and lives elsewhere.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path

EMPHASIS_TYPES = ("color_bloom", "color_only", "light_only",
                  "none")
# Safety caps only (execution layer).  The AI chooses inside
# these; values outside are named-field correction targets,
# never silently clamped into a different judgment.
STRENGTH_RANGE = (0.0, 1.0)
WINDOW_BEFORE_RANGE = (0.05, 0.40)
WINDOW_AFTER_RANGE = (0.10, 0.60)
# fix165 speed coupling caps: existing execution caps
# (slow floor 0.50 janetto-scale, fast cap 1.12 fix105).
SPEED_SLOW_RANGE = (0.50, 0.95)
SPEED_FAST_RANGE = (1.0, 1.12)
SPEED_WINDOW_RANGE = (0.10, 1.20)

_HUE_NAMES = (
    (15, "赤"), (45, "橙"), (75, "黄"), (150, "緑"),
    (195, "シアン"), (255, "青"), (300, "紫"),
    (345, "ピンク"), (361, "赤"))


def _f(value, default=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def hue_name(rgb):
    """Japanese colour name for an (r, g, b) 0..1 triple."""
    if not rgb or len(rgb) != 3:
        return "不明"
    r, g, b = [max(0.0, min(1.0, _f(c, 0.0))) for c in rgb]
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn < 0.08:
        return "白" if mx > 0.75 else "灰"
    if mx == r:
        h = (60.0 * ((g - b) / (mx - mn))) % 360.0
    elif mx == g:
        h = 60.0 * ((b - r) / (mx - mn)) + 120.0
    else:
        h = 60.0 * ((r - g) / (mx - mn)) + 240.0
    for limit, name in _HUE_NAMES:
        if h < limit:
            return name
    return "赤"


def _frame_metrics(frames):
    """Per-frame metrics for an (n, h, w, 3) float32 array.

    Returns dict of 1-D arrays plus per-frame mean RGB of the
    high-saturation pixels (the effect colour) and their
    centroid.  Measurement only.
    """
    import numpy as np

    rgb = frames
    mx = rgb.max(axis=3)
    mn = rgb.min(axis=3)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6),
                   0.0)
    luma = (0.2126 * rgb[:, :, :, 0] + 0.7152 * rgb[:, :, :, 1]
            + 0.0722 * rgb[:, :, :, 2])
    hi = (sat > 0.45) & (mx > 0.35)
    n, h, w = hi.shape
    hi_area = hi.reshape(n, -1).mean(axis=1)
    bright_area = (luma > 0.75).reshape(n, -1).mean(axis=1)
    # Centre vs edge: a camera move changes the whole frame
    # (edges included); a skill flash is local.  Discount the
    # edge component so pans/zooms do not read as peaks.
    cy0, cy1 = h // 4, h - h // 4
    cx0, cx1 = w // 4, w - w // 4
    centre = hi[:, cy0:cy1, cx0:cx1].reshape(n, -1).mean(axis=1)
    edge_mask = np.ones((h, w), dtype=bool)
    edge_mask[cy0:cy1, cx0:cx1] = False
    edge = hi[:, edge_mask].mean(axis=1)
    diff = np.zeros(n, dtype=np.float64)
    if n > 1:
        diff[1:] = np.abs(
            luma[1:] - luma[:-1]).reshape(n - 1, -1).mean(axis=1)
    mean_sat = sat.reshape(n, -1).mean(axis=1)
    mean_luma = luma.reshape(n, -1).mean(axis=1)
    # Effect colour + centroid per frame (high-sat pixels).
    hi_rgb = np.zeros((n, 3), dtype=np.float64)
    centroid = np.full((n, 2), 0.5, dtype=np.float64)
    ys, xs = np.mgrid[0:h, 0:w]
    for i in range(n):
        m = hi[i]
        cnt = int(m.sum())
        if cnt < 8:
            continue
        hi_rgb[i] = rgb[i][m].mean(axis=0)
        centroid[i, 0] = float(xs[m].mean()) / max(1, w - 1)
        centroid[i, 1] = float(ys[m].mean()) / max(1, h - 1)
    score = (2.2 * hi_area + 1.1 * bright_area
             + 0.9 * centre - 0.7 * edge + 1.5 * diff)
    return {
        "score": score, "hi_area": hi_area,
        "bright_area": bright_area, "centre": centre,
        "edge": edge, "diff": diff, "mean_sat": mean_sat,
        "mean_luma": mean_luma, "hi_rgb": hi_rgb,
        "centroid": centroid,
    }


def _decode_frames(video, start, duration, ffmpeg, fps=60,
                   width=480, height=270):
    """Decode a segment to an (n, h, w, 3) float32 array."""
    import numpy as np

    cmd = [str(ffmpeg), "-hide_banner", "-nostats",
           "-ss", f"{max(0.0, start):.3f}",
           "-t", f"{max(0.05, duration):.3f}",
           "-i", str(video),
           "-vf", f"scale={width}:{height},fps={fps}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proc = subprocess.run(cmd, capture_output=True, timeout=180)
    frame_bytes = width * height * 3
    raw = proc.stdout or b""
    n = len(raw) // frame_bytes
    if n <= 0:
        return None
    arr = np.frombuffer(raw[:n * frame_bytes],
                        dtype=np.uint8).reshape(
                            n, height, width, 3)
    return arr.astype(np.float32) / 255.0


def _audio_peak_ratio(video, start, duration, ffmpeg,
                      peak_t):
    """Game-audio RMS near the peak vs the segment median.

    Auxiliary material only; None when the source has no
    audio or decoding fails.  Never breaks detection.
    """
    try:
        import numpy as np

        cmd = [str(ffmpeg), "-hide_banner", "-nostats",
               "-ss", f"{max(0.0, start):.3f}",
               "-t", f"{max(0.05, duration):.3f}",
               "-i", str(video), "-vn", "-ac", "1",
               "-ar", "8000", "-f", "s16le", "-"]
        proc = subprocess.run(cmd, capture_output=True,
                              timeout=60)
        raw = proc.stdout or b""
        if len(raw) < 1600:
            return None
        samples = np.frombuffer(
            raw[:len(raw) // 2 * 2],
            dtype=np.int16).astype(np.float64) / 32768.0
        win = 400  # 50ms at 8kHz
        n = len(samples) // win
        if n < 4:
            return None
        rms = np.sqrt((samples[:n * win].reshape(n, win) ** 2)
                      .mean(axis=1))
        med = float(np.median(rms))
        if med <= 1e-6:
            return None
        idx = int(round(peak_t / 0.05))
        lo = max(0, idx - 6)
        hi = min(n, idx + 7)
        near = float(rms[lo:hi].max()) if hi > lo else med
        return round(near / med, 3)
    except Exception:
        return None


def detect_peak_candidates(video, start, duration, kill_rel,
                           ffmpeg="ffmpeg", max_candidates=3,
                           fps=60):
    """Measure effect-peak candidates in one shot segment.

    ``start``/``duration`` address the source file;
    ``kill_rel`` is the kill time relative to the segment.
    Candidate times are segment-relative.  Returns a list of
    candidate dicts (possibly empty).  Measurement only: the
    AI decides whether any of these is worth emphasising.
    """
    try:
        import numpy as np
    except Exception:
        return []
    frames = _decode_frames(video, start, duration, ffmpeg,
                            fps=fps)
    if frames is None or len(frames) < 8:
        return []
    m = _frame_metrics(frames)
    score = m["score"]
    n = len(score)
    half = max(2, int(round(0.25 * fps)))
    jump = np.zeros(n, dtype=np.float64)
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        neigh = np.concatenate([
            score[lo:max(lo, i - 2)], score[i + 3:hi]])
        base = float(np.median(neigh)) if len(neigh) else 0.0
        jump[i] = score[i] - base
    # Local maxima above a floor, merged within 0.3s.
    floor = 0.010
    peaks = []
    for i in range(n):
        if jump[i] < floor:
            continue
        lo = max(0, i - 2)
        hi = min(n, i + 3)
        if jump[i] < jump[lo:hi].max():
            continue
        peaks.append(i)
    peaks.sort(key=lambda i: -jump[i])
    chosen = []
    merge = max(1, int(round(0.30 * fps)))
    for i in peaks:
        if any(abs(i - j) <= merge for j in chosen):
            continue
        chosen.append(i)
        if len(chosen) >= max_candidates:
            break
    chosen.sort()
    out = []
    for rank, i in enumerate(chosen):
        t = i / float(fps)
        # Duration: contiguous width above half the jump.
        lo = i
        while lo > 0 and jump[lo - 1] > jump[i] * 0.5:
            lo -= 1
        hi = i
        while hi < n - 1 and jump[hi + 1] > jump[i] * 0.5:
            hi += 1
        rgb = [round(float(c), 3) for c in m["hi_rgb"][i]]
        cx, cy = (float(m["centroid"][i][0]),
                  float(m["centroid"][i][1]))
        x_label = "左" if cx < 0.38 else (
            "右" if cx > 0.62 else "中央")
        y_label = "上" if cy < 0.38 else (
            "下" if cy > 0.62 else "中")
        out.append({
            "peak_id": rank + 1,
            "time": round(t, 3),
            "duration": round(max(1, hi - lo + 1) / fps, 3),
            "strength": round(
                max(0.0, min(1.0, jump[i] / 0.08)), 3),
            "jump": round(float(jump[i]), 4),
            "color_name": hue_name(rgb),
            "color_rgb": rgb,
            "glow_area": round(float(m["hi_area"][i]), 4),
            "position": f"{x_label}・{y_label}",
            "position_xy": [round(cx, 3), round(cy, 3)],
            "kill_offset": round(t - float(kill_rel or 0.0), 3),
            "mean_saturation": round(
                float(m["mean_sat"][i]), 3),
            "mean_luminance": round(
                float(m["mean_luma"][i]), 3),
            "audio_rms_ratio": _audio_peak_ratio(
                video, start, duration, ffmpeg, t),
        })
    return out


def validate_ai_choice(obj, candidates):
    """Validate the AI's effect-peak JSON.

    Returns (choice, problems).  ``choice`` is None when any
    problem exists; problems name the offending fields so the
    caller can re-ask with a named correction (existing gate
    style).  Nothing is silently clamped into a different
    judgment; safety caps are validation bounds.
    """
    problems = []
    if not isinstance(obj, dict):
        return None, ["effect_peak: JSON objectではない"]
    ids = [c.get("peak_id") for c in candidates or []]
    peak_id = obj.get("peak_id")
    if peak_id is not None:
        if isinstance(peak_id, bool) or not isinstance(
                peak_id, int) or peak_id not in ids:
            problems.append(
                f"peak_id: 候補{ids}のどれか、またはnull"
                f"（現在 {peak_id!r}）")
    emphasis = obj.get("emphasis")
    if emphasis not in EMPHASIS_TYPES:
        problems.append(
            f"emphasis: {EMPHASIS_TYPES}のどれか"
            f"（現在 {emphasis!r}）")
    if peak_id is None and emphasis not in (None, "none"):
        problems.append(
            "emphasis: peak_id=nullならnone")
    strength = _f(obj.get("strength"))
    if peak_id is not None and (
            strength is None
            or not (STRENGTH_RANGE[0] <= strength
                    <= STRENGTH_RANGE[1])):
        problems.append(
            f"strength: {STRENGTH_RANGE[0]}-{STRENGTH_RANGE[1]}"
            f"（現在 {obj.get('strength')!r}）")
    wb = _f(obj.get("window_before"))
    if peak_id is not None and (
            wb is None or not (WINDOW_BEFORE_RANGE[0] <= wb
                               <= WINDOW_BEFORE_RANGE[1])):
        problems.append(
            f"window_before: {WINDOW_BEFORE_RANGE[0]}-"
            f"{WINDOW_BEFORE_RANGE[1]}秒"
            f"（現在 {obj.get('window_before')!r}）")
    wa = _f(obj.get("window_after"))
    if peak_id is not None and (
            wa is None or not (WINDOW_AFTER_RANGE[0] <= wa
                               <= WINDOW_AFTER_RANGE[1])):
        problems.append(
            f"window_after: {WINDOW_AFTER_RANGE[0]}-"
            f"{WINDOW_AFTER_RANGE[1]}秒"
            f"（現在 {obj.get('window_after')!r}）")
    dim = obj.get("dim_before")
    if peak_id is not None and not isinstance(dim, bool):
        problems.append(
            f"dim_before: true/false（現在 {dim!r}）")
    reason = obj.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        problems.append("reason: 日本語の理由が必須")
    # fix165: speed coupling is part of the same AI judgment.
    speed = None
    if "speed_mode" in obj:
        speed, sprob = validate_speed_choice(obj)
        problems.extend(sprob)
        if peak_id is None and speed and \
                speed.get("speed_mode") not in (None, "none"):
            problems.append(
                "speed_mode: peak_id=nullならnone")
    if problems:
        return None, problems
    choice = {
        "peak_id": peak_id,
        "emphasis": emphasis or "none",
        "strength": round(strength, 3)
        if strength is not None else 0.0,
        "window_before": round(wb, 3) if wb is not None else 0.15,
        "window_after": round(wa, 3) if wa is not None else 0.35,
        "dim_before": bool(dim),
        "reason": reason.strip(),
    }
    if speed is not None:
        choice.update(speed)
    return choice, []




def validate_speed_choice(obj):
    """fix165: validate AI speed-coupling fields."""
    problems = []
    mode = obj.get("speed_mode")
    if mode not in ("none", "slow_into_peak"):
        problems.append(
            f"speed_mode: none/slow_into_peak"
            f"（現在 {mode!r}）")
        return None, problems
    if mode == "none":
        return {"speed_mode": "none"}, []
    slow = _f(obj.get("slow_speed"))
    if slow is None or not (SPEED_SLOW_RANGE[0] <= slow
                            <= SPEED_SLOW_RANGE[1]):
        problems.append(
            f"slow_speed: {SPEED_SLOW_RANGE[0]}-"
            f"{SPEED_SLOW_RANGE[1]}（現在 "
            f"{obj.get('slow_speed')!r}）")
    fast = _f(obj.get("restore_speed"))
    if fast is None or not (SPEED_FAST_RANGE[0] <= fast
                            <= SPEED_FAST_RANGE[1]):
        problems.append(
            f"restore_speed: {SPEED_FAST_RANGE[0]}-"
            f"{SPEED_FAST_RANGE[1]}（現在 "
            f"{obj.get('restore_speed')!r}）")
    sw = _f(obj.get("slow_window"))
    if sw is None or not (SPEED_WINDOW_RANGE[0] <= sw
                          <= SPEED_WINDOW_RANGE[1]):
        problems.append(
            f"slow_window: {SPEED_WINDOW_RANGE[0]}-"
            f"{SPEED_WINDOW_RANGE[1]}秒（現在 "
            f"{obj.get('slow_window')!r}）")
    rw = _f(obj.get("restore_window"))
    if rw is None or not (SPEED_WINDOW_RANGE[0] <= rw
                          <= SPEED_WINDOW_RANGE[1]):
        problems.append(
            f"restore_window: {SPEED_WINDOW_RANGE[0]}-"
            f"{SPEED_WINDOW_RANGE[1]}秒（現在 "
            f"{obj.get('restore_window')!r}）")
    if problems:
        return None, problems
    return {
        "speed_mode": mode,
        "slow_speed": round(slow, 3),
        "restore_speed": round(fast, 3),
        "slow_window": round(sw, 3),
        "restore_window": round(rw, 3),
    }, []


def _split_segments(segments, points):
    """Split speed segments at the given source times."""
    out = []
    for seg in segments:
        start = _f(seg.get("start"), 0.0)
        end = _f(seg.get("end"), start)
        speed = _f(seg.get("speed"), 1.0)
        cuts = [start] + sorted(
            p for p in points if start < p < end) + [end]
        for a, b in zip(cuts, cuts[1:]):
            if b - a >= 0.01:
                out.append({"start": round(a, 3),
                            "end": round(b, 3),
                            "speed": speed})
    return out


def _segments_output_duration(segments):
    return sum((s["end"] - s["start"]) / max(0.05, s["speed"])
               for s in segments)


def build_speed_segments(existing, total_dur, peak_t, choice):
    """fix165: execute the AI's speed coupling judgment.

    Slow just before the AI-chosen peak, restore at/after
    impact, on top of the director's existing ramp.  Total
    output duration is preserved (music sync / shot length)
    by compensating in a lead-in window before the slow
    window and, if needed, the restore window, all inside
    the existing safety caps (0.50 slow floor, 1.12 fast
    cap).  Game audio follows the same segments via atempo
    in the existing render.  Returns (segments, info) or
    (None, info) when the AI judged no speed change.
    """
    info = {"mode": (choice or {}).get("speed_mode")}
    if not choice or choice.get("speed_mode") != \
            "slow_into_peak":
        return None, info
    total = max(0.1, _f(total_dur, 0.1))
    peak = max(0.0, min(total, _f(peak_t, 0.0)))
    segs = [dict(s) for s in (existing or [])
            if isinstance(s, dict)]
    if not segs:
        segs = [{"start": 0.0, "end": total, "speed": 1.0}]
    orig_out = _segments_output_duration(segs)
    orig_peak_out = map_source_to_output(peak, segs)
    slow_start = max(0.0, peak - choice["slow_window"])
    restore_end = min(total, peak + choice["restore_window"])
    lead_start = max(0.0, slow_start - choice["slow_window"])
    segs = _split_segments(
        segs, [lead_start, slow_start, peak, restore_end])
    for seg in segs:
        mid = (seg["start"] + seg["end"]) / 2.0
        if slow_start <= mid < peak:
            seg["speed"] = choice["slow_speed"]
        elif peak <= mid < restore_end:
            seg["speed"] = choice["restore_speed"]
    # Duration compensation: spread the slow window's extra
    # time thinly over every segment outside the slow/
    # restore windows (common speed factor, cap 1.12), so
    # total output duration and music sync are preserved
    # without a concentrated fast-forward stretch.  If the
    # cap cannot absorb it, the remaining delta is logged
    # in info, never hidden.
    delta = _segments_output_duration(segs) - orig_out
    if delta > 0.001:
        pool = []
        for seg in segs:
            mid = (seg["start"] + seg["end"]) / 2.0
            if slow_start <= mid < restore_end:
                continue
            pool.append(seg)
        if pool:
            lo_f, hi_f = 1.0, 1.30
            for _ in range(40):
                mid_f = (lo_f + hi_f) / 2.0
                trial = [dict(sg) for sg in segs]
                for sg in trial:
                    m2 = (sg["start"] + sg["end"]) / 2.0
                    if slow_start <= m2 < restore_end:
                        continue
                    sg["speed"] = min(
                        SPEED_FAST_RANGE[1],
                        sg["speed"] * mid_f)
                if _segments_output_duration(trial) > orig_out:
                    lo_f = mid_f
                else:
                    hi_f = mid_f
            factor = (lo_f + hi_f) / 2.0
            for seg in pool:
                seg["speed"] = round(min(
                    SPEED_FAST_RANGE[1],
                    seg["speed"] * factor), 3)
    new_out = _segments_output_duration(segs)
    info.update({
        "peak_source_t": round(peak, 3),
        "slow_window": [round(slow_start, 3),
                        round(peak, 3)],
        "restore_window": [round(peak, 3),
                           round(restore_end, 3)],
        "slow_speed": choice["slow_speed"],
        "restore_speed": choice["restore_speed"],
        "orig_output_dur": round(orig_out, 3),
        "new_output_dur": round(new_out, 3),
        "duration_delta_s": round(new_out - orig_out, 3),
        "peak_output_shift_s": round(
            map_source_to_output(peak, segs)
            - orig_peak_out, 3),
        "segments": segs,
    })
    return segs, info


AI_SCHEMA = {
    "type": "object",
    "properties": {
        "peak_id": {"type": ["integer", "null"]},
        "emphasis": {"type": "string",
                     "enum": list(EMPHASIS_TYPES)},
        "strength": {"type": "number"},
        "window_before": {"type": "number"},
        "window_after": {"type": "number"},
        "dim_before": {"type": "boolean"},
        "speed_mode": {"type": "string",
                       "enum": ["none", "slow_into_peak"]},
        "slow_speed": {"type": "number"},
        "restore_speed": {"type": "number"},
        "slow_window": {"type": "number"},
        "restore_window": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["peak_id", "emphasis", "strength",
                 "window_before", "window_after",
                 "dim_before", "speed_mode", "slow_speed",
                 "restore_speed", "slow_window",
                 "restore_window", "reason"],
}


def build_prompt(shot_info, candidates):
    """Material + question for the vision AI.  Candidates are
    measurements; the judgment is entirely the AI's."""
    lines = [
        "あなたはLoLモンタージュの演出判断AIです。",
        "添付画像は各候補について「ピーク直前・ピーク・"
        "ピーク直後」の順です。",
        "プログラムが映像から測ったスキル/スキン"
        "エフェクトの発光候補を提示します。どれを強調するか、"
        "強調しないか、強さ、窓の長さ、直前を淡く抑えるか、"
        "速度を連動させるかは全てあなたの判断です。",
        "敵や味方のエフェクト、カメラ移動、画面遷移など"
        "主人公の見せ場でない候補は選ばないでください。"
        "全候補が不適なら peak_id=null, emphasis=none, "
        "speed_mode=none が正当な判断です。",
        "山場shotは強く、通常shotは軽くか無し、という配分も"
        "あなたの判断です。プログラムは強制しません。"
        "前回montage_42は全shot dim_before=falseで強調の"
        "実測差が弱かった。ピーク直前を淡く抑えるdim_before=trueは"
        "発光を跳ねとして見せるjanetto型の対比で、山場では"
        "有力候補。使うかどうかはあなたの判断です。",
        "",
        f"# shot材料: {json.dumps(shot_info, ensure_ascii=False)}",
        "# 候補（測定値）:",
    ]
    for c in candidates:
        _beat = c.get("beat_offset_ms")
        lines.append(
            f"- peak_id={c['peak_id']}: 時刻{c['time']}s "
            f"キル{c['kill_offset']:+.2f}s "
            f"色={c['color_name']} 強さ測定{c['strength']} "
            f"発光面積{c['glow_area']} 位置{c['position']} "
            f"持続{c['duration']}s "
            f"音RMS比{c['audio_rms_ratio']} "
            f"最寄りダウンビート差="
            f"{_beat if _beat is not None else '不明'}ms")
    lines += [
        "",
        "JSONだけを返してください:",
        '{"peak_id": 候補番号またはnull, '
        '"emphasis": "color_bloom|color_only|light_only|none", '
        '"strength": 0.0-1.0, "window_before": 0.05-0.40, '
        '"window_after": 0.10-0.60, "dim_before": true/false, '
        '"speed_mode": "none|slow_into_peak", '
        '"slow_speed": 0.50-0.95, "restore_speed": 1.0-1.12, '
        '"slow_window": 0.10-1.20, '
        '"restore_window": 0.10-1.20, '
        '"reason": "日本語の理由"}',
        "speed_mode=slow_into_peakは選んだピーク直前を"
        "slow_speedでスローにしピーク直後をrestore_speedで"
        "戻す判断です。ショット尺と音楽同期はプログラムが"
        "補償しますがピークの拍位置がずれる場合があるため、"
        "拍材料を見て判断してください。速度を変えない判断も"
        "正当です。"
        "各候補の最寄りダウンビート差msは材料です"
        "(montage_42はピーク平均403msずれ)。slow_window/"
        "restore_windowとslow_speedの組み合わせでピークを"
        "拍へ寄せる判断も、寄せない判断もあなたの自由です。"
        "プログラムは強制しません。",
    ]
    return "\n".join(lines)


def _champion_material(cfg):
    cfg = cfg or {}
    try:
        from . import champion_dict as _cd
    except Exception:
        try:
            import champion_dict as _cd  # type: ignore
        except Exception:
            return ""
    return _cd.champion_material_text(
        cfg.get("protagonist_champion"),
        cfg.get("protagonist_skin_name"),
        cfg.get("protagonist_skin_id"))



def _slim_beat_info(beat_info):
    """fix197: prompt material without the full downbeat
    list (per-candidate beat_offset_ms already carries the
    measured offset; the raw list only bloated the prompt)."""
    bi = beat_info if isinstance(beat_info, dict) else {}
    return {k: bi.get(k) for k in
            ("kill_output_s", "nearest_beat_delta_s")
            if bi.get(k) is not None}


def judge_shot(shot, source_video, seg_start, seg_dur,
               kill_rel, cfg, progress=print, beat_info=None,
               keep_alive=0):
    """Detect candidates and ask the vision AI for one shot.

    Returns the record stored on shot["effect_peak"].  Never
    raises for AI/detection failure: the record carries
    status="ai_failed"/"no_candidates" explicitly and the
    shot simply gets no emphasis (logged, not silent).
    """
    cfg = cfg or {}
    ffmpeg = cfg.get("ffmpeg") or "ffmpeg"
    sid = shot.get("shot_id") or "shot"
    t0 = time.monotonic()
    try:
        candidates = detect_peak_candidates(
            source_video, seg_start, seg_dur, kill_rel,
            ffmpeg=ffmpeg)
    except Exception as exc:
        candidates = []
        progress(f"  [EFFECT_PEAK] {sid} detection failed: "
                 f"{exc}")
    # fix182: per-candidate peak-to-beat offset material.
    _bi = beat_info if isinstance(beat_info, dict) else {}
    _base = _bi.get("peak_base_output_s")
    _downs = [b for b in (_bi.get("downbeats") or [])
              if isinstance(b, (int, float))]
    if isinstance(_base, (int, float)) and _downs:
        for _c in candidates:
            _peak_out = float(_base) + float(_c["time"])
            _nearest = min(_downs,
                           key=lambda b: abs(b - _peak_out))
            _c["beat_offset_ms"] = round(
                (_peak_out - _nearest) * 1000.0, 1)
    record = {
        "candidates": candidates,
        "ai": None,
        "status": "no_candidates",
        "detect_s": round(time.monotonic() - t0, 2),
    }
    if not candidates:
        progress(f"  [EFFECT_PEAK] {sid} candidates=0 "
                 f"status=no_candidates")
        return record
    events = [e for e in (shot.get("events") or [])
              if isinstance(e, dict)]
    shot_info = {
        "shot_id": sid,
        "tier": shot.get("ai_tier"),
        "is_finale": bool(shot.get("is_finale")),
        "skillshot": bool(shot.get("skillshot")),
        "killer": next((e.get("killer") for e in events
                        if e.get("killer")), None),
        "victim": next((e.get("victim") for e in events
                        if e.get("victim")), None),
        "kill_rel_s": round(float(kill_rel or 0.0), 3),
        "shot_duration_s": round(float(seg_dur or 0.0), 3),
        "beat": _slim_beat_info(beat_info),
        "skin": shot.get("skin_name") or shot.get("skin_id")
        or "不明（測定した発光色を材料に）",
        # fix171 champion/skin dictionary material (only
        # the relevant entry; measured hue stays ground
        # truth, judgment is the AI's).
        "champion_material": _champion_material(cfg),
    }
    try:
        from . import video_critic as vc
    except Exception:
        import video_critic as vc  # type: ignore
    model = cfg.get("vlm_model") or vc.VLM_MODEL
    url = cfg.get("ollama_url") or vc.VLM_URL
    # fix192: hard budget 150s (was 240s; montage_44 shots
    # 007-012 all timed out at 240s = ~1440s of pure wait,
    # then proceeded without emphasis anyway).  A cut judge
    # keeps proceeding without emphasis, never error-stop.
    # Soft budget 90s: a validation retry is only spent
    # when the first answer came back inside it.
    import os as _os
    timeout = int(cfg.get(
        "effect_peak_timeout",
        _os.environ.get("MONTAGE_EFFECT_PEAK_TIMEOUT", 150)))
    soft_timeout = int(cfg.get("effect_peak_soft_timeout", 90))
    prompt = build_prompt(shot_info, candidates)
    problems = None
    with tempfile.TemporaryDirectory(
            prefix="effect-peak-") as tmp:
        frames = []
        for c in candidates:
            for label, dt in (("before", -0.18),
                              ("peak", 0.0),
                              ("after", 0.22)):
                t = seg_start + max(
                    0.0, min(seg_dur - 0.05, c["time"] + dt))
                fp = Path(tmp) / (
                    f"{sid}_p{c['peak_id']}_{label}.jpg")
                # fix197: 224px tiles (sheet 672x378).
                # Measured 2026-12-23 on montage_45 shots
                # 1-3: current 448px sheet + ctx16384 +
                # predict400 timed out 150s even isolated;
                # slim sheet + ctx8192 + predict256 judged
                # 3/3 in 9.4-17.6s, same peak_id/emphasis
                # as montage_45 shot-001.  Batch judging
                # (3 shots/call) agreed 0/3 (all none) and
                # was rejected.
                r = vc._extract_frame(source_video, t, fp,
                                      ffmpeg, width=224)
                if r:
                    frames.append(r)
        # fix186: 9 separate images = 10744 prompt tokens
        # (ollama server log, montage_43) and 240s timeouts
        # under LoL+VLM VRAM contention.  One 3x3 contact
        # sheet (rows=candidates, cols=before/peak/after)
        # keeps all frames at ~1 image of tokens.
        if len(frames) >= 3 and len(frames) % 3 == 0:
            sheet = Path(tmp) / f"{sid}_sheet.jpg"
            rows = len(frames) // 3
            layout = "|".join(
                f"{(i % 3) * 224}_{(i // 3) * 126}"
                for i in range(len(frames)))
            cmd = [str(ffmpeg), "-y", "-hide_banner",
                   "-nostats"]
            for fp in frames:
                cmd += ["-i", str(fp)]
            cmd += ["-filter_complex",
                    f"xstack=inputs={len(frames)}:"
                    f"layout={layout}[v]",
                    "-map", "[v]", "-frames:v", "1",
                    "-q:v", "3", str(sheet)]
            try:
                import subprocess as _sp
                r = _sp.run(cmd, stdout=_sp.DEVNULL,
                            stderr=_sp.PIPE, timeout=60)
                if (r.returncode == 0 and sheet.is_file()
                        and sheet.stat().st_size >= 200):
                    frames = [sheet]
                    prompt = (
                        "添付画像は3x3コンタクトシートです。"
                        "行=候補peak_id順、列=before/peak/after。"
                        "\n" + prompt)
            except Exception:
                pass
        if not frames:
            record["status"] = "ai_failed"
            record["error"] = "frame extraction failed"
            progress(f"  [EFFECT_PEAK] {sid} status=ai_failed "
                     f"error=frame extraction failed")
            return record
        for attempt in range(3):
            ask = prompt
            if problems:
                ask = (prompt + "\n\n# 前回回答の問題"
                       "（名前付き訂正）:\n- "
                       + "\n- ".join(problems)
                       + "\n問題のフィールドだけ直して"
                         "JSON全体を返してください。")
            try:
                obj = vc._ask_vlm(
                    ask, frames, model, url, timeout,
                    progress=progress, keep_alive=keep_alive,
                    # fix197: slim sheet fits ctx8192
                    # (measured above); ctx16384 KV at
                    # 5.5GB VRAM starved the judge.
                    schema=AI_SCHEMA, num_ctx=8192,
                    num_predict=256, temperature=0.2)
            except Exception as exc:
                record["status"] = "ai_failed"
                record["error"] = f"{type(exc).__name__}: {exc}"
                progress(f"  [EFFECT_PEAK] {sid} "
                         f"status=ai_failed error={exc}")
                return record
            choice, problems = validate_ai_choice(
                obj, candidates)
            if choice is not None:
                record["ai"] = choice
                record["status"] = (
                    "ai_none" if choice["peak_id"] is None
                    else "ai_selected")
                record["attempts"] = attempt + 1
                break
            progress(f"  [EFFECT_PEAK] {sid} attempt"
                     f"{attempt} problems={problems}")
            if time.monotonic() - t0 > soft_timeout:
                record["status"] = "ai_failed"
                record["error"] = (
                    "invalid AI JSON past soft budget "
                    f"{soft_timeout}s (no retry): "
                    + "; ".join(problems or []))
                break
        else:
            record["status"] = "ai_failed"
            record["error"] = (
                "invalid AI JSON after retries: "
                + "; ".join(problems or []))
    record["judge_s"] = round(time.monotonic() - t0, 2)
    ai = record.get("ai") or {}
    progress(
        f"  [EFFECT_PEAK] {sid} candidates={len(candidates)} "
        f"status={record['status']} peak_id={ai.get('peak_id')} "
        f"emphasis={ai.get('emphasis')} "
        f"strength={ai.get('strength')} "
        f"dim_before={ai.get('dim_before')} "
        f"speed={ai.get('speed_mode')} "
        f"reason={ai.get('reason')}")
    return record


def _gauss(t_var, centre, width):
    return (f"exp(-pow(({t_var}-{centre:.3f})/{width:.3f},2))")


def effect_mask_expr(strength=1.0, center=None, width=0.15):
    """fix215: luminance x saturation mask (0..1), HUD excluded.

    Bright saturated pixels only (skill/skin VFX proxy; lolnam
    measured median 0.71% of frame). Bottom HUD band, bottom-
    right minimap and top scoreboard band are forced to 0 so
    HP/UI elements there never enhance. HP bars over champions
    cannot be excluded spatially; the AI time window limits it.
    geq expression over r/g/b in 0..255, X/Y/W/H/T available.
    """
    mx = "max(max(r(X,Y),g(X,Y)),b(X,Y))/255"
    mn = "min(min(r(X,Y),g(X,Y)),b(X,Y))/255"
    sat = f"if(gt({mx},0.001),({mx}-{mn})/{mx},0)"
    lum = ("(0.2126*r(X,Y)+0.7152*g(X,Y)"
           "+0.0722*b(X,Y))/255")
    mask = (f"clip(({lum}-0.35)/0.25,0,1)"
            f"*clip(({sat}-0.35)/0.30,0,1)")
    excl = ("(1-lt(0.88*H,Y))*(1-gt(0.06*H,Y))"
            "*(1-lt(0.78*W,X)*lt(0.72*H,Y))")
    env = "1"
    if center is not None:
        env = _gauss("T", center, max(0.06, width))
    return f"255*{strength:.3f}*{mask}*{excl}*{env}"


def effect_mask_graph(tag, branch, center, width,
                      window_before=None,
                      window_after=None):
    """fix215 fast mask graph (geq measured 55.8s/2s@1080p VM,
    too slow). Mask = |enhanced-base| difference: saturation
    lift changes only saturated pixels, grey/base pixels diff
    ~0, so alpha follows effect pixels in their own colour.
    HUD/minimap/scoreboard bands blacked on the mask, feather
    gblur, AI window envelope via alpha fades."""
    fade_in = max(0.10, width * 2)
    st = max(0.0, center - fade_in)
    # fix222: AI asymmetric window honoured; fade length
    # stays >=0.10s (anti-flicker envelope convention).
    if window_before is not None:
        fade_in = max(0.10, float(window_before))
        st = max(0.0, center - fade_in)
    _fade_out = fade_in
    _out_st = center + width
    if window_after is not None:
        _fade_out = max(0.10, float(window_after))
        _out_st = center
    return (
        f"format=gbrp,split[{tag}base][{tag}src];"
        f"[{tag}src]{branch}[{tag}enh];"
        f"[{tag}enh]split[{tag}enh2][{tag}diffsrc];"
        f"[{tag}base]split[{tag}base2][{tag}diffbase];"
        f"[{tag}diffsrc][{tag}diffbase]"
        f"blend=all_mode=difference,scale=iw/2:ih/2,format=gray,"
        "eq=contrast=3.0:brightness=-0.35,"
        "drawbox=x=0:y=ih*0.88:w=iw:h=ih*0.12:color=black:t=fill,"
        "drawbox=x=0:y=0:w=iw:h=ih*0.06:color=black:t=fill,"
        "drawbox=x=iw*0.78:y=ih*0.72:w=iw*0.22:h=ih*0.28:"
        "color=black:t=fill,gblur=sigma=3,scale=iw*2:ih*2:flags=bilinear,format=yuva420p,"
        f"fade=t=in:st={st:.3f}:d={fade_in:.3f}:alpha=1,"
        f"fade=t=out:st={_out_st:.3f}:"
        f"d={_fade_out:.3f}:alpha=1,alphaextract[{tag}mask];"
        f"[{tag}enh2][{tag}mask]alphamerge[{tag}fx];"
        f"[{tag}base2][{tag}fx]overlay=format=auto,"
        "format=yuv420p")


def effect_mask_stats(rgb, strength=1.0):
    """fix215 log metrics on an (h,w,3) 0..1 array.

    Returns mask_pct (mask>0.5 share), non-effect mean colour
    change if enhanced by saturation lift, effect change.
    Measurement only; mirrors effect_mask_expr thresholds.
    """
    import numpy as np
    a = np.asarray(rgb, dtype=np.float64)
    mx = a.max(axis=2); mn = a.min(axis=2)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0)
    lum = 0.2126*a[:,:,0] + 0.7152*a[:,:,1] + 0.0722*a[:,:,2]
    mask = (np.clip((lum-0.35)/0.25,0,1)
            * np.clip((sat-0.35)/0.30,0,1))
    h, w = mask.shape
    mask[int(h*0.88):,:] = 0; mask[:int(h*0.06),:] = 0
    mask[int(h*0.72):, int(w*0.78):] = 0
    grey = lum[:,:,None]
    enh = np.clip(grey + (a-grey)*(1+0.55*strength), 0, 1)
    out = a + (enh-a)*mask[:,:,None]
    change = np.abs(out-a).mean(axis=2)
    sel = mask > 0.5
    return {
        "mask_pct": round(float(sel.mean()*100), 3),
        "mask_mean": round(float(mask.mean()), 4),
        "non_effect_change": round(
            float(change[~sel].mean()) if (~sel).any() else 0.0, 4),
        "effect_change": round(
            float(change[sel].mean()) if sel.any() else 0.0, 4),
    }


def emphasis_filters(shot):
    """fix215: AI-chosen emphasis, effect pixels only.

    Base grade is fixed: no whole-screen saturation/brightness/
    gamma lift and no dim_before (that moved the base). The
    enhanced branch (hue-preserving saturation/brightness in
    the pixel's own colour direction) is composited through
    the luminance x saturation mask, HUD/minimap excluded,
    inside the AI window envelope only. Outside mask/window
    pixels are the untouched base.
    """
    rec = (shot or {}).get("effect_peak") or {}
    ai = rec.get("ai") or {}
    if rec.get("status") != "ai_selected" \
            or ai.get("peak_id") is None \
            or ai.get("emphasis") in (None, "none"):
        return []
    cand = next((c for c in rec.get("candidates") or []
                 if c.get("peak_id") == ai.get("peak_id")),
                None)
    if not cand:
        return []
    peak = float(cand["time"]) + float(
        rec.get("pad_before") or 0.0)
    strength = max(0.0, min(1.0, _f(ai.get("strength"), 0.0)))
    if strength <= 0.0:
        return []
    wb = _f(ai.get("window_before"), None)
    wa = _f(ai.get("window_after"), None)
    if wb is None or wa is None:
        # fix215: window is an AI decision; missing = no
        # program-completed window (recorded upstream).
        return []
    width = max(0.06, (wb + wa) / 4.0)
    emphasis = ai.get("emphasis")
    sat_lift = 0.55 * strength if emphasis in (
        "color_bloom", "color_only") else 0.0
    bright_lift = 0.10 * strength if emphasis in (
        "color_bloom", "light_only") else 0.0
    if not sat_lift and not bright_lift:
        return []
    branch = (f"eq=saturation={1+sat_lift:.3f}"
              f":brightness={bright_lift:.3f}")
    return [effect_mask_graph("ep", branch, peak, width)]

def map_source_to_output(t, segments):
    """Map source-relative time through speed segments."""
    if not segments:
        return float(t)
    out = 0.0
    for seg in segments:
        start = _f(seg.get("start"), 0.0)
        end = _f(seg.get("end"), start)
        speed = max(0.05, _f(seg.get("speed"), 1.0))
        if t <= end:
            return out + max(0.0, t - start) / speed
        out += max(0.0, end - start) / speed
    return out


def measure_window_delta(video, peak_out_t, ffmpeg="ffmpeg"):
    """Post-render QA: saturation/luminance at the peak vs
    just before it, on the rendered shot file.  Numbers so
    ineffectiveness is visible; measurement only."""
    try:
        import numpy as np

        vals = {}
        for label, t in (("before", peak_out_t - 0.40),
                         ("peak", peak_out_t)):
            frames = _decode_frames(
                video, max(0.0, t), 0.05, ffmpeg, fps=20)
            if frames is None or len(frames) == 0:
                return None
            m = _frame_metrics(frames[:1])
            # fix181: local glow metrics too (full-frame mean
            # dilutes a local flash; montage_42 QA read weak).
            vals[label] = {
                # fix215 mask log: mask % / non-effect change
                **({"mask_" + k: v for k, v in
                    effect_mask_stats(frames[0]).items()}
                   if label == "peak" else {}),
                "saturation": round(
                    float(m["mean_sat"][0]), 4),
                "luminance": round(
                    float(m["mean_luma"][0]), 4),
                "glow_area": round(
                    float(m["hi_area"][0]), 4),
                "bright_area": round(
                    float(m["bright_area"][0]), 4),
                "centre_glow": round(
                    float(m["centre"][0]), 4),
            }
        vals["delta_saturation"] = round(
            vals["peak"]["saturation"]
            - vals["before"]["saturation"], 4)
        vals["delta_luminance"] = round(
            vals["peak"]["luminance"]
            - vals["before"]["luminance"], 4)
        for _k in ("glow_area", "bright_area", "centre_glow"):
            vals[f"delta_{_k}"] = round(
                vals["peak"][_k] - vals["before"][_k], 4)
        return vals
    except Exception:
        return None


# fix169: beat-sync measurement report (measurement only;
# editing/AI judgment unchanged, no forced alignment).
def _nearest_offset_ms(t, beats):
    vals = [float(b) for b in (beats or [])
            if isinstance(b, (int, float))]
    if t is None or not vals:
        return None
    nearest = min(vals, key=lambda b: abs(b - t))
    return round((t - nearest) * 1000.0, 1)


def beat_sync_report(shots, beats, downbeats=None):
    """Per-shot kill / AI-chosen effect-peak offset in ms
    from the nearest intended beat (downbeats preferred,
    matching measure_beat_sync's kill reference).  Kill
    output time = output_start + pre_kill_seconds (same
    basis as measure_beat_sync).  Peak output time maps
    the AI-chosen peak through the shot speed ramp.
    Pure measurement; never changes editing."""
    ref = downbeats if downbeats else beats
    rows = []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        out_start = shot.get("output_start")
        pre = shot.get("pre_kill_seconds")
        if pre is None and isinstance(
                shot.get("ai_edit"), dict):
            pre = shot["ai_edit"].get("pre_kill_seconds")
        kill_t = None
        if isinstance(out_start, (int, float)) and \
                isinstance(pre, (int, float)):
            kill_t = float(out_start) + float(pre)
        peak_t = None
        peak_id = None
        ep = shot.get("effect_peak") or {}
        ai = ep.get("ai") or {}
        if ai.get("peak_id") is not None:
            peak_id = ai.get("peak_id")
            for cand in ep.get("candidates") or []:
                if cand.get("peak_id") == peak_id and \
                        isinstance(out_start, (int, float)):
                    src_t = float(cand.get("time") or 0.0) + \
                        float(ep.get("pad_before") or 0.0)
                    ramp = shot.get("speed_ramp") or {}
                    segs = (ramp.get("segments")
                            if isinstance(ramp, dict)
                            else ramp) or []
                    peak_t = float(out_start) + \
                        map_source_to_output(src_t, segs)
                    break
        rows.append({
            "shot_id": shot.get("shot_id"),
            "kill_output_s": (round(kill_t, 3)
                              if kill_t is not None
                              else None),
            "kill_offset_ms": _nearest_offset_ms(kill_t, ref),
            "peak_id": peak_id,
            "peak_output_s": (round(peak_t, 3)
                              if peak_t is not None
                              else None),
            "peak_offset_ms": _nearest_offset_ms(peak_t, ref),
        })

    def _summary(key):
        vals = [abs(r[key]) for r in rows
                if r.get(key) is not None]
        if not vals:
            return {"count": 0, "mean_abs_ms": None,
                    "max_abs_ms": None}
        return {"count": len(vals),
                "mean_abs_ms": round(
                    sum(vals) / len(vals), 1),
                "max_abs_ms": round(max(vals), 1)}

    return {
        "reference": "downbeats" if downbeats else "beats",
        "shots": rows,
        "kill": _summary("kill_offset_ms"),
        "effect_peak": _summary("peak_offset_ms"),
    }
