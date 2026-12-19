"""One-click montage pipeline (fix89)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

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
        "MONTAGE_VLM_MODEL", "qwen3-vl-janetto-v3:latest"),
    "vlm_url": os.environ.get(
        "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434"),
    "vlm_timeout": int(os.environ.get(
        "MONTAGE_VLM_TIMEOUT", "120")),
    "use_janetto_refs": True,
    "ref_frames_per_shot": 3,
}


def _duration_steps(lo, hi):
    out, d = [], lo
    while d <= hi + 1e-6:
        out.append(round(d, 2))
        d += 0.5
    return out


def select_music_segment(analysis, duration_range, climax_position):
    beats = analysis.get("beats") or []
    downbeats = analysis.get("downbeats") or []
    energy = analysis.get("energy_curve") or []
    bpm = analysis.get("bpm")
    total = analysis.get("duration", 60.0)
    if not energy:
        energy = [0.5] * int(total * 2)
    climax_idx = max(range(len(energy)), key=lambda i: energy[i])
    climax_t = climax_idx * 0.5
    lo, hi = duration_range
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
            beats_in = [b - s for b in beats if s <= b <= e]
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
                "beats_in": [round(b - s, 3) for b in beats
                             if s <= b <= e],
                "downbeats_in": [round(d - s, 3) for d in downbeats
                                 if s <= d <= e],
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
    dur = min(total, hi)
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
        "beats_in": [round(b, 3) for b in beats if b <= dur],
        "downbeats_in": [round(d, 3) for d in downbeats
                         if d <= dur],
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
    if not timeline_json:
        return []
    raw = timeline_json.get("frames") or timeline_json.get("events") or []
    events, kill_times = [], []
    for item in raw:
        evs = (item.get("events")
               if isinstance(item, dict) and "events" in item
               else [item])
        if isinstance(evs, dict):
            evs = [evs]
        for e in evs:
            if not isinstance(e, dict):
                continue
            ts = (e.get("timestamp") or e.get("time") or
                  (e.get("payload") or {}).get("gameTime"))
            if ts is None:
                continue
            ts = float(ts)
            if ts > 1e6:
                ts = ts / 1000.0
            kind = (e.get("type") or e.get("EventName") or "").upper()
            payload = e.get("payload") or e
            if "KILL" in kind:
                events.append({
                    "time": round(ts, 3), "type": "kill",
                    "killer": payload.get("killerId")
                    or payload.get("killer"),
                    "victim": payload.get("victimId")
                    or payload.get("victim"),
                    "assists": payload.get("assistingParticipantIds")
                    or [],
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
    for e in events:
        if e["type"] == "kill":
            near = [x for x in by_time if abs(x - e["time"]) <= 10.0]
            e["multi_kill_count"] = max(1, len(near))
    skills = [e for e in events if e["type"] == "skill"]
    for e in events:
        if e["type"] == "kill":
            recent = [s for s in skills
                      if 0 <= e["time"] - s["time"] <= 2.5]
            e["skillshot"] = bool(recent)
    events.sort(key=lambda e: e["time"])
    return events


def _parse_replay(replay_path):
    try:
        import urllib.request
        mid = Path(replay_path).stem
        with urllib.request.urlopen(
                f"http://127.0.0.1:8765/match/{mid}/timeline",
                timeout=5) as r:
            return json.loads(r.read())
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["node", "rofl-parser/dist/cli.js", replay_path, "--json"],
            capture_output=True, text=True, timeout=60)
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except Exception:
        pass
    return {}


def _snap(t, grid, tol):
    if not grid:
        return t
    near = min(grid, key=lambda g: abs(g - t))
    return near if abs(near - t) <= tol else t


def _snap_duration(dur, beats):
    if not beats or len(beats) < 2:
        return dur
    gaps = [beats[i + 1] - beats[i]
            for i in range(len(beats) - 1)]
    gaps = [g for g in gaps if 0.3 < g < 1.0]
    if not gaps:
        return dur
    period = sorted(gaps)[len(gaps) // 2]
    n = max(1, round(dur / period))
    return round(n * period, 3)


def _speed_ramp(dur, kill_rel, is_final, energy_curve=None,
                shot_music_start=0.0, skillshot=False):
    climax_slow = 0.55
    if energy_curve:
        idx = int(shot_music_start * 2)
        idx = max(0, min(len(energy_curve) - 1, idx))
        energy = energy_curve[idx]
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
    pre_cfg = cfg["pre_kill_seconds"]
    post_cfg = cfg["post_kill_seconds"]
    beats = music.get("beats_in") or []
    downbeats = music.get("downbeats_in") or []
    duration = music["duration"]
    climax = music.get("climax_t", duration * 0.8)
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
    kills = [e for e in events if e["type"] == "kill"]
    if not kills:
        kills = ([{"time": b, "type": "beat",
                   "skillshot": False, "multi_kill_count": 1}
                  for b in beats if b >= pre]
                 or [{"time": pre, "type": "beat",
                      "skillshot": False, "multi_kill_count": 1}])
    kills.sort(key=lambda e: e["time"])
    shot_dur = _snap_duration(pre + post_cfg, beats)
    max_shots = max(1, int(duration // shot_dur))
    for k in kills:
        score = 0.0
        if k.get("skillshot"):
            score += 3.0
        mk = k.get("multi_kill_count", 1)
        if mk >= 2:
            score += 2.0 + 0.3 * (mk - 2)
        score += 0.5 * (k["time"] / max(duration, 1.0))
        k["_score"] = score
    ranked = sorted(kills, key=lambda k: (-k["_score"], k["time"]))
    selected_kills, last_t = [], -1e9
    for k in ranked:
        if k["time"] - last_t < shot_dur * 0.8:
            continue
        selected_kills.append(k)
        last_t = k["time"]
        if len(selected_kills) >= max_shots:
            break
    if not selected_kills:
        selected_kills = kills[:max_shots]
    selected_kills.sort(key=lambda k: k["time"])
    shots, out_cursor = [], 0.0
    for i, k in enumerate(selected_kills):
        is_final = (i == len(selected_kills) - 1)
        if beats:
            out_cursor = _snap(
                out_cursor, beats, cfg["beat_snap_tolerance"])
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
            "multi_kill_count": k.get("multi_kill_count", 1),
            "multi_kill": k.get("multi_kill_count", 1) >= 2,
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
            "music": {"start": music["start"], "end": music["end"],
                      "duration": duration, "bpm": music.get("bpm"),
                      "beats": beats, "downbeats": downbeats,
                      "climax_t": climax},
            "config": cfg}


def solve_camera_for_shots(shot_plan, cfg):
    try:
        from . import camera_solver as cs
        has_solve_smooth = hasattr(cs, "solve_smooth")
    except ImportError:
        cs = None
        has_solve_smooth = False
    try:
        from .camera_presets import (
            generate_preset_keys, apply_rate_limits,
            compute_velocity_profile)
        has_presets = True
    except ImportError:
        has_presets = False
    preset_count = fallback_count = hermite_count = 0
    for idx, shot in enumerate(shot_plan["shots"]):
        is_first_shot = (idx == 0)
        ai_preset = shot.get("ai_camera_preset")
        if ai_preset and has_presets:
            try:
                kill_rel = max(0.1, shot["anchor_time"]
                               - shot["start"])
                total_dur = max(0.3, shot["end"] - shot["start"])
                keys = generate_preset_keys(
                    ai_preset,
                    kill_rel=kill_rel,
                    total_dur=total_dur,
                    fps=cfg["fps"],
                    dist_mult=shot.get(
                        "ai_camera_distance_mult", 1.0),
                    is_first_shot=is_first_shot)
                keys = apply_rate_limits(keys)
                shot["camera"]["scene_keyframes"] = keys
                shot["camera"]["key_count"] = len(keys)
                shot["camera"]["solver"] = f"ai_preset:{ai_preset}"
                shot["camera"]["velocity_profile"] = \
                    compute_velocity_profile(keys)
                preset_count += 1
                continue
            except Exception as exc:
                print(f"[WARN] preset {ai_preset} failed "
                      f"({shot['shot_id']}): "
                      f"{type(exc).__name__}: {exc}")
        pos = None
        for ev in shot["events"]:
            p = ev.get("position")
            if isinstance(p, dict):
                pos = (p.get("x", 0.0), p.get("y", 0.0),
                       p.get("z", 0.0))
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
                print(f"[WARN] solve_smooth failed "
                      f"({shot['shot_id']}): "
                      f"{type(exc).__name__}: {exc}")
                keys = None
        if keys and len(keys) > 6:
            shot["camera"]["scene_keyframes"] = keys
            shot["camera"]["key_count"] = len(keys)
            shot["camera"]["solver"] = "hermite"
            if has_presets:
                shot["camera"]["velocity_profile"] = \
                    compute_velocity_profile(keys)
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
    print(f"[INFO] camera: ai_preset={preset_count}, "
          f"hermite={hermite_count}, fallback={fallback_count} "
          f"(total={total})")
    for shot in shot_plan["shots"]:
        vp = (shot.get("camera") or {}).get("velocity_profile")
        if vp:
            print(
                f"  [VEL] {shot['shot_id']}: "
                f"max_vel={vp['max_velocity_deg_per_s']}deg/s, "
                f"max_accel="
                f"{vp['max_acceleration_deg_per_s2']}deg/s², "
                f"jumps={vp['velocity_change_frames']}")
    if cfg.get("replayonly_mode"):
        skipped = 0
        for shot in shot_plan["shots"]:
            solver = (shot.get("camera") or {}).get("solver", "")
            if not solver.startswith(("ai_preset", "hermite")):
                shot["skip_render"] = True
                shot["skip_reason"] = (
                    f"replayonly_no_3d_camera (solver={solver})")
                skipped += 1
        if skipped:
            print(f"  [REPLAYONLY] {skipped} shots forced to "
                  f"placeholder (no 3D camera)")
    return shot_plan


def _probe_video_info(path):
    proc = subprocess.run(
        [FFPROBE, "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True)
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return None
    duration = float(data.get("format", {}).get("duration", 0) or 0)
    video = audio = None
    for stream in data.get("streams", []):
        ct = stream.get("codec_type")
        if ct == "video" and video is None:
            video = {
                "width": int(stream.get("width", 0)),
                "height": int(stream.get("height", 0)),
                "fps": _parse_fps(stream.get("r_frame_rate", "0/1")),
            }
        elif ct == "audio" and audio is None:
            audio = {
                "codec": stream.get("codec_name"),
                "channels": int(stream.get("channels", 2) or 2),
                "sample_rate": int(stream.get("sample_rate", 48000)
                                   or 48000),
            }
    if not video:
        return None
    return {**video, "duration": duration, "audio": audio}


def _has_audio(path):
    info = _probe_video_info(path)
    return bool(info and info.get("audio"))


def _parse_fps(rate_str):
    if "/" in rate_str:
        num, den = rate_str.split("/")
        return float(num) / max(1.0, float(den))
    try:
        return float(rate_str)
    except (TypeError, ValueError):
        return float(FPS)


def _select_lut(shot, cfg):
    name = shot.get("ai_lut") or (
        "sun" if shot.get("skillshot") else
        "warm" if shot.get("is_finale") else
        "greencut")
    fname = (cfg.get("luts") or {}).get(name)
    if not fname:
        return None
    p = Path(cfg.get("lut_dir", "luts")) / fname
    return str(p) if p.is_file() else None


def _prepare_shot_timing(shot, source_duration, cfg):
    anchor = shot["anchor_time"]
    ss = shot["start"]
    to = shot["end"]
    pad_before = 0.0
    if ss < 0:
        pad_before = min(-ss, cfg["pre_roll_freeze_max"])
        ss = 0.0
    dur = to - ss
    if dur <= 0:
        dur = min(cfg["min_shot_seconds"], source_duration)
    if ss + dur > source_duration:
        dur = max(0.3, source_duration - ss)
    kill_rel = anchor - ss
    if kill_rel < 0 or kill_rel > dur:
        kill_rel = dur * 0.6
    kill_rel += pad_before
    total_dur = dur + pad_before
    return ss, dur, kill_rel, pad_before, total_dur


def _atempo_chain(speed):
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
    kill_f = max(1, round(kill_rel * fps))
    dur_f = max(1, round(total_dur * fps))
    post_f = max(1, dur_f - kill_f)
    if shot["is_finale"]:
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
    if "ai_punch" in shot:
        punch = shot["ai_punch"]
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
    if not beat_times or len(beat_times) < 2:
        return empty
    bt = sorted(float(b) for b in beat_times)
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
    if not filters:
        progress("  [GRADE] nothing applied")
        subprocess.run(
            [FFMPEG, "-y", "-hide_banner", "-nostats",
             "-i", str(in_video), "-c", "copy",
             str(out_video)],
            check=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        return
    fc = ";".join(filters)
    cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
           "-i", str(in_video),
           "-filter_complex", fc, "-map", cur]
    if has_audio:
        cmd += ["-map", "0:a?", "-c:a", "copy"]
    cmd += ["-c:v", "libx264", "-crf", str(cfg["crf"]),
            "-preset", cfg["preset"], "-pix_fmt", "yuv420p",
            str(out_video)]
    subprocess.run(cmd, check=True,
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)
    progress(
        f"  [GRADE] bloom={cfg.get('bloom_enabled', True)}, "
        f"pulse={bool(bp['brightness_expr'])}, "
        f"breath={bool(bp['zoom_breath_expr'])}, "
        f"period={bp['period']}")


def _render_shot_base(shot, source_video, cfg, out_path,
                      fps, source_duration, has_audio):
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
        f"scale={w}:{h}:force_original_aspect_ratio=decrease",
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
    ]
    lut_name = (shot.get("ai_lut") or
                ("sun" if shot.get("skillshot") else
                 "warm" if shot.get("is_finale") else
                 "greencut"))
    lut = _select_lut(shot, cfg)
    if lut:
        filters.append(
            f"lut3d=file={lut}:interp=tetrahedral")
        curves = _build_lut_curves(lut_name)
        if curves:
            filters.append(curves)
    filters.append(f"fps={fps}")
    z_expr = _build_zoom_expr(shot, kill_rel, total_dur, fps, cfg)
    kf_a = max(0.0, kill_rel - KILL_FLASH_SECONDS / 2)
    kf_b = kill_rel + KILL_FLASH_SECONDS / 2
    shake_scale = shot.get("ai_shake", 1.0)
    shake_amp = cfg.get("shake_amplitude", 10.0) * shake_scale
    shake_freq = cfg.get("shake_frequency", 100.0)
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
    kfb = shot.get("ai_flash_brightness",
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
        sat_val = shot.get(
            "ai_saturation",
            cfg.get("skillshot_saturation", 1.35))
        sat_expr = (
            f"if(lt(t,{kill_rel - 0.05:.3f}),0.75,"
            f"{sat_val:.3f})")
        eq_parts.append(f"saturation='{sat_expr}'")
        contrast_val = shot.get(
            "ai_contrast",
            cfg.get("skillshot_contrast", 1.08))
        eq_parts.append(f"contrast={contrast_val}")
    filters.append(f"eq={':'.join(eq_parts)}:eval=frame")
    ca = cfg["kill_ca_shift"]
    if is_skill:
        ss_a = max(0.0, kill_rel
                   - cfg["skillshot_ca_window"][0] - 0.10)
        ss_b = kill_rel + cfg["skillshot_ca_window"][1] + 0.10
        skill_val = ca + 6
        rh = (
            f"if(between(t,{kf_a:.3f},{kf_b:.3f}),{ca},"
            f"if(between(t,{ss_a:.3f},{ss_b:.3f}),"
            f"{skill_val},2))")
        bh = (
            f"if(between(t,{kf_a:.3f},{kf_b:.3f}),-{ca},"
            f"if(between(t,{ss_a:.3f},{ss_b:.3f}),"
            f"-{skill_val},-2))")
        filters.append(f"rgbashift=rh='{rh}':bh='{bh}'")
        color_map = cfg.get("skillshot_colors", {})
        color_hex = color_map.get(
            shot.get("ai_skillshot_color", "gold"),
            color_map.get("gold", "0xFFD700"))
        overlay_a = cfg.get("skillshot_overlay_alpha", 0.22)
        filters.append(
            f"drawbox=x=0:y=0:w=iw:h=ih:"
            f"color={color_hex}@{overlay_a}:t=fill:"
            f"enable='between(t,{kf_a:.3f},{kf_b:.3f})'")
    else:
        filters.append(
            f"rgbashift="
            f"rh='if(between(t,{kf_a:.3f},{kf_b:.3f}),"
            f"{ca},2)':"
            f"bh='if(between(t,{kf_a:.3f},{kf_b:.3f}),"
            f"-{ca},-2)'")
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
    if not text and shot.get("multi_kill") \
            and shot.get("multi_kill_count", 1) >= 2:
        text = f"{shot['multi_kill_count']} KILL"
    if text:
        safe = text.replace("'", "\\'")
        filters.append(
            f"drawtext=text='{safe}':"
            f"fontcolor=white:fontsize=96:"
            f"x=(w-text_w)/2:y=h*0.14:"
            f"shadowcolor=black:shadowx=4:shadowy=4:"
            f"enable='between(t,{kf_a:.3f},"
            f"{kf_b + 0.8:.3f})'")
    if is_skill and not shot.get("ai_text"):
        filters.append(
            f"drawtext=text='SKILLSHOT':"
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
           "-i", source_video]
    if has_audio:
        g_b = cfg["game_audio_buildup_vol"]
        g_k = cfg["game_audio_kill_vol"]
        g_n = cfg["game_audio_normal_vol"]
        af = (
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
        audio_args = ["-map", "1:a:0", "-c:a", "aac",
                      "-b:a", "192k", "-shortest"]
    cmd += ["-vf", vf] + audio_args + [
        "-c:v", "libx264", "-crf", str(cfg["crf"]),
        "-preset", cfg["preset"], str(out_path)]
    subprocess.run(cmd, check=True,
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)


def _apply_speed_ramp_per_segment(in_path, out_path, ramp, fps,
                                   has_audio, target_dur=None):
    segs = ramp.get("segments") or []
    if not segs or all(abs(s["speed"] - 1.0) < 0.01
                       for s in segs):
        subprocess.run(
            [FFMPEG, "-y", "-hide_banner", "-nostats",
             "-i", str(in_path), "-c", "copy", str(out_path)],
            check=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        return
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
            f"setpts=PTS/{speed:.4f}[v{i}]")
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
    if has_audio:
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
               "-i", str(in_path),
               "-filter_complex", fc,
               "-map", "[vout]", "-map", "[aout]",
               "-c:v", "libx264", "-crf", "18",
               "-preset", "medium",
               "-c:a", "aac", "-b:a", "192k",
               str(out_path)]
    else:
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
               "-i", str(in_path),
               "-filter_complex", fc,
               "-map", "[vout]",
               "-c:v", "libx264", "-crf", "18",
               "-preset", "medium", "-an",
               str(out_path)]
    subprocess.run(cmd, check=True,
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)


def _xfade_chain(clips_and_durations, out_path, fade_duration,
                 transition="fade", fade_in=0.5, fade_out=1.0,
                 has_audio=False):
    if len(clips_and_durations) == 1:
        path, dur = clips_and_durations[0]
        fo_st = max(0.5, dur - fade_out)
        vf = (f"fade=t=in:st=0:d={fade_in:.3f},"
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
        subprocess.run(cmd, check=True,
                       stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE)
        return
    inputs = []
    for path, _ in clips_and_durations:
        inputs += ["-i", str(path)]
    shortest = min(d for _, d in clips_and_durations)
    fade = min(fade_duration, shortest * 0.4)
    n = len(clips_and_durations)
    vparts = []
    prev = "[0:v]"
    cumulative = clips_and_durations[0][1]
    for i in range(1, n):
        offset = max(0.0, cumulative - fade)
        out_label = f"[vx{i}]" if i < n - 1 else "[vx]"
        is_last_pair = (i == n - 1)
        trans = ("fadeblack"
                 if is_last_pair and transition == "dip_finale"
                 else "fade")
        vparts.append(
            f"{prev}[{i}:v]xfade=transition={trans}:"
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
            if i < n - 1:
                trim_dur = max(0.1, dur - fade)
                aparts.append(
                    f"[{i}:a]atrim=0:{trim_dur:.3f},"
                    f"asetpts=PTS-STARTPTS[a{i}]")
            else:
                aparts.append(
                    f"[{i}:a]asetpts=PTS-STARTPTS[a{i}]")
        a_in = "".join(f"[a{i}]" for i in range(n))
        aparts.append(f"{a_in}concat=n={n}:v=0:a=1[aout]")
    fc = ";".join(vparts + aparts)
    if has_audio:
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
               *inputs, "-filter_complex", fc,
               "-map", "[vf]", "-map", "[aout]",
               "-c:v", "libx264", "-crf", "18",
               "-preset", "medium",
               "-c:a", "aac", "-b:a", "192k",
               "-pix_fmt", "yuv420p", str(out_path)]
    else:
        cmd = [FFMPEG, "-y", "-hide_banner", "-nostats",
               *inputs, "-filter_complex", fc,
               "-map", "[vf]",
               "-c:v", "libx264", "-crf", "18",
               "-preset", "medium", "-an",
               "-pix_fmt", "yuv420p", str(out_path)]
    subprocess.run(cmd, check=True,
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)


def _generate_placeholder_shot(shot, cfg, out_path):
    dur = max(0.3, (shot.get("output_end", 0)
                    - shot.get("output_start", 0)))
    w, h = cfg["resolution"]
    fps = cfg["fps"]
    subprocess.run([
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
    ], check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)


def _render_one_shot_worker(shot, idx, source_video, cfg,
                            tmp_dir, fps, source_duration,
                            has_audio):
    try:
        if shot.get("skip_render"):
            return (idx, None, 0.0, has_audio,
                    f"skipped: {shot.get('skip_reason', 'unknown')}")
        base = tmp_dir / f"base-{idx:03d}.mp4"
        ramped = tmp_dir / f"shot-{idx:03d}.mp4"
        _render_shot_base(shot, source_video, cfg, base, fps,
                          source_duration, has_audio)
        target_dur = (shot.get("output_end", 0)
                      - shot.get("output_start", 0))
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
    m_start = music["start"]
    m_dur = music["duration"]
    bgm_vol = cfg["bgm_volume"]
    game_vol = cfg["game_volume"]
    vid_info = _probe_video_info(video_with_game)
    vid_dur = vid_info["duration"] if vid_info else 0.0
    src_dur = _audio_duration(audio_file)
    effective_bgm = min(m_dur, max(0.1, src_dur - m_start))
    if effective_bgm < vid_dur - 0.1:
        progress(
            f"  [WARN] 音楽({effective_bgm:.2f}s)が映像"
            f"({vid_dur:.2f}s)より短い → "
            f"映像を{effective_bgm:.2f}sに切り詰めます")
    fo_st = max(0.5, m_dur - 1.0)
    fc = (
        f"[1:a]atrim=start={m_start:.3f}:duration={m_dur:.3f},"
        f"asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d=0.5,"
        f"afade=t=out:st={fo_st:.3f}:d=1.0,"
        f"volume={bgm_vol}[bgm];"
        f"[0:a]volume={game_vol}[game];"
        f"[bgm][game]amix=inputs=2:duration=shortest:"
        f"dropout_transition=2[aout]"
    )
    out_path = Path(out_mp4)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-y", "-hide_banner", "-nostats",
         "-i", str(video_with_game),
         "-i", audio_file,
         "-filter_complex", fc,
         "-map", "0:v:0", "-map", "[aout]",
         "-c:v", "copy",
         "-c:a", "aac", "-b:a", "192k",
         "-shortest", "-movflags", "+faststart",
         str(out_path)],
        check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    return str(out_path)


def render_final_mp4(shot_plan, source_video, audio_file,
                     out_mp4, cfg, progress=print):
    shots = shot_plan["shots"]
    music = shot_plan["music"]
    fps = cfg["fps"]
    info = _probe_video_info(source_video)
    source_dur = info["duration"] if info else 60.0
    has_audio = bool(info and info.get("audio"))
    progress(f"  source: {source_dur:.1f}s, "
             f"{len(shots)} shots, audio="
             f"{'yes' if has_audio else 'no'}")
    max_rounds = max(1, int(cfg.get("critic_max_rounds", 1)))
    with tempfile.TemporaryDirectory(prefix="montage-") as tmp:
        tmp = Path(tmp)
        final_path = out_mp4
        for round_idx in range(max_rounds + 1):
            shots = shot_plan["shots"]
            progress(
                f"  [RENDER] round {round_idx + 1}/"
                f"{max_rounds + 1}")
            rendered_by_idx = {}
            workers = max(
                1, int(cfg.get("parallel_workers", 1)))
            with ThreadPoolExecutor(
                    max_workers=workers) as ex:
                futures = {
                    ex.submit(
                        _render_one_shot_worker,
                        shot, i, source_video, cfg, tmp,
                        fps, source_dur, has_audio): i
                    for i, shot in enumerate(shots)}
                for fut in as_completed(futures):
                    idx, path, dur_s, ha, err = fut.result()
                    if err:
                        progress(
                            f"  shot {idx + 1} FAILED: "
                            f"{err.splitlines()[0][:160]}")
                        placeholder = (
                            tmp / f"shot-{idx:03d}-"
                                   f"placeholder.mp4")
                        try:
                            _generate_placeholder_shot(
                                shots[idx], cfg, placeholder)
                            ph_dur = max(
                                0.3,
                                shots[idx].get("output_end", 0)
                                - shots[idx].get(
                                    "output_start", 0))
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
            progress("  mixing BGM + game audio...")
            _mix_bgm_with_game_audio(
                graded, audio_file, round_out, cfg, music,
                progress=progress)
            final_path = round_out
            if round_idx >= max_rounds:
                break
            progress("  [CRITIC] evaluating rendered video...")
            from . import video_critic
            updated_plan, changed = video_critic.critic_round(
                shot_plan, round_out, cfg, tmp,
                progress=progress)
            if isinstance(updated_plan, list):
                shot_plan["shots"] = updated_plan
            elif (isinstance(updated_plan, dict)
                    and updated_plan is not shot_plan):
                shot_plan.clear()
                shot_plan.update(updated_plan)
            if changed == 0:
                progress("  [CRITIC] no shots boosted")
                if round_out != out_mp4:
                    Path(out_mp4).parent.mkdir(
                        parents=True, exist_ok=True)
                    Path(round_out).replace(out_mp4)
                    final_path = out_mp4
                break
            progress(f"  [CRITIC] {changed} shots boosted, "
                     f"re-rendering...")
    return final_path


def analyze_music(audio_file):
    cache_dir = (Path.home() / ".cache" / "montage_studio"
                 / "music_analysis")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = None
    try:
        st = Path(audio_file).stat()
        h = hashlib.sha256()
        h.update(str(Path(audio_file).resolve()).encode())
        h.update(str(st.st_size).encode())
        h.update(str(int(st.st_mtime)).encode())
        cache_key = h.hexdigest()[:16]
        cache_file = cache_dir / f"{cache_key}.json"
        if cache_file.is_file():
            try:
                cached = json.loads(
                    cache_file.read_text(encoding="utf-8"))
                if cached.get("schema") == "MUSIC_ANALYSIS_V1":
                    data = cached.get("data") or {}
                    if data.get("beats"):
                        data["cache_hit"] = True
                        return data
            except Exception:
                pass
    except Exception:
        cache_file = None
    result = None
    try:
        from .beat_this_env import analyze_via_worker, status
        if status().get("state") == "ready":
            beats, downbeats, _ = analyze_via_worker(audio_file)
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
        while t < total:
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
            cache_file.write_text(
                json.dumps({"schema": "MUSIC_ANALYSIS_V1",
                            "data": result},
                           ensure_ascii=False),
                encoding="utf-8")
        except Exception:
            pass
    return result


def _audio_duration(audio_file):
    p = subprocess.run(
        [FFPROBE, "-v", "quiet", "-show_entries",
         "format=duration", "-of", "csv=p=0", audio_file],
        capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 60.0


def _energy_curve(audio_file, total):
    p = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", audio_file,
         "-af", "astats=metadata=1:reset=22050,"
                "ametadata=print:key=lavfi.astats.Overall."
                "RMS_level",
         "-f", "null", "-"],
        capture_output=True, text=True)
    vals = []
    for line in p.stderr.splitlines():
        m = re.search(r"RMS_level=([-0-9.]+)", line)
        if m:
            try:
                vals.append(float(m.group(1)))
            except ValueError:
                pass
    if not vals:
        return [0.5] * int(total * 2)
    lo, hi = min(vals), max(vals)
    span = max(1e-6, hi - lo)
    norm = [(v - lo) / span for v in vals]
    target = int(total * 2)
    if len(norm) >= target:
        return norm[:target]
    return [norm[min(len(norm) - 1,
                     int(i * len(norm) / max(1, target)))]
            for i in range(target)]


def _estimate_bpm(energy):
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
    while bpm < 60:
        bpm *= 2
    while bpm > 180:
        bpm /= 2
    return round(bpm, 1)


def _bpm_from_beats(beats):
    if len(beats) < 2:
        return 120.0
    gaps = [beats[i + 1] - beats[i]
            for i in range(len(beats) - 1)]
    gaps = [g for g in gaps if g > 0.05]
    if not gaps:
        return 120.0
    median = sorted(gaps)[len(gaps) // 2]
    return round(60.0 / median, 1)


def _adapt_for_short_music(audio_file, cfg, progress):
    source_dur = _audio_duration(audio_file)
    target_lo, target_hi = cfg["target_duration_seconds"]
    if source_dur >= target_lo:
        return cfg, {
            "adapted": False,
            "source_dur": round(source_dur, 2),
            "target": (target_lo, target_hi),
        }
    new_lo = max(8.0, round(source_dur * 0.5, 1))
    new_hi = round(source_dur, 1)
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
    cfg = dict(DEFAULT_CONFIG)
    if config:
        cfg.update(config)
    if progress is None:
        progress = lambda msg: print(f"[montage] {msg}",
                                     flush=True)
    if not audio_file or not Path(audio_file).is_file():
        raise FileNotFoundError(
            f"Music file not found: {audio_file}")
    source_video = recording_path or replay_path
    if not source_video or not Path(source_video).is_file():
        raise FileNotFoundError(
            "Neither recording nor replay file exists")
    timings = {}
    t0 = time.monotonic()
    progress("Checking music duration...")
    cfg, adapt_info = _adapt_for_short_music(
        audio_file, cfg, progress)
    timings["adapt"] = round(time.monotonic() - t0, 2)
    t1 = time.monotonic()
    progress("Analyzing music...")
    analysis = analyze_music(audio_file)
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
    events = extract_replay_events(replay_path)
    timings["replay_parse"] = round(
        time.monotonic() - t1, 2)
    kills = [e for e in events if e["type"] == "kill"]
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
    if shot_plan["shots"]:
        s0 = shot_plan["shots"][0]
        shot_dur = round(
            s0["output_end"] - s0["output_start"], 2)
        progress(
            f"  {len(shot_plan['shots'])} shots "
            f"(shot_dur={shot_dur}s, "
            f"from {len(kills)} kills)")
    progress(
        f"  [CFG] ai_director={cfg.get('ai_director')}, "
        f"env={os.environ.get('MONTAGE_AI_DIRECTOR', '1')}, "
        f"model={os.environ.get('MONTAGE_AI_MODEL', 'qwen3-janetto-text-v2:latest')}, "
        f"vlm_model={cfg.get('vlm_model')}")
    t1 = time.monotonic()
    progress("AI director judgment...")
    from .ai_director import apply_ai_director
    shot_plan = apply_ai_director(shot_plan, cfg, progress)
    timings["ai_director"] = round(
        time.monotonic() - t1, 2)
    ai_info = shot_plan.get("ai_director") or {}
    progress(
        f"  [AI] final: enabled={ai_info.get('enabled')}, "
        f"model={ai_info.get('model')}, "
        f"applied={ai_info.get('applied_fields', 0)}, "
        f"error={ai_info.get('error', '')}")
    t1 = time.monotonic()
    progress("Solving camera keyframes...")
    shot_plan = solve_camera_for_shots(shot_plan, cfg)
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
    critic_info = shot_plan.get("critic") or {}
    if critic_info:
        progress(
            f"  [CRITIC] final: model={critic_info.get('model')}, "
            f"status={critic_info.get('status')}, "
            f"evaluated={critic_info.get('evaluated', 0)}, "
            f"changed={critic_info.get('changed', 0)}")
    return {
        "output": final,
        "shots": shot_plan["shots"],
        "music": shot_plan["music"],
        "analysis": analysis,
        "events": events,
        "ai_director": shot_plan.get("ai_director"),
        "critic": shot_plan.get("critic"),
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
    result = one_click_pipeline(
        replay_path=args.replay,
        recording_path=args.recording,
        audio_file=args.music,
        out_mp4=args.output)
    print(f"[montage] Done: {result['output']}")


if __name__ == "__main__":
    main()