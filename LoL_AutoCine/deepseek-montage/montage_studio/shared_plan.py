"""Canonical shot plan shared by 2D and 3D versions (fix90)."""
from __future__ import annotations

import json
from pathlib import Path


def build_canonical_plan(kills, mapping, segment, cfg):
    """Build version-agnostic shot plan.

    Args:
        kills: extract_replay_events() output (kill_game_time, skillshot, ...)
        mapping: kill_id -> recording_time dict (from killscene correspondence)
        segment: select_music_segment() output (start, end, beats_in, ...)
        cfg: config dict

    Returns:
        {
          "shots": [canonical shot dicts],
          "music": {...},
          "config": {...},
          "sources": {
            "replay_dir": str,
            "recording_dir": str,
          }
        }

    Each shot has:
        kill_game_time: game/replay timeline seconds
        kill_recording_time: recording timeline seconds (from mapping)
        pre_duration, post_duration: timeline-independent
        source_2d: filled by attach_sources_2d()
        source_3d: filled by attach_sources_3d()
    """
    pre = cfg["pre_kill_seconds"]
    post = cfg["post_kill_seconds"]
    beats = segment.get("beats_in") or []
    duration = segment["duration"]

    # Select kills (existing scoring logic)
    selected = _select_kills(kills, pre, post, duration, beats, cfg)

    shots = []
    out_cursor = 0.0
    for i, k in enumerate(selected):
        is_final = (i == len(selected) - 1)
        if beats:
            out_cursor = _snap(out_cursor, beats,
                                cfg["beat_snap_tolerance"])
        shot_id = f"shot-{i + 1:03d}"
        kill_id = k.get("kill_id") or f"kill-{i:03d}"
        kill_game = float(k["time"])
        kill_rec = mapping.get(kill_id)
        shots.append({
            "shot_id": shot_id,
            "kill_id": kill_id,
            "kill_game_time": round(kill_game, 3),
            "kill_recording_time": (round(float(kill_rec), 3)
                                     if kill_rec is not None
                                     else None),
            "pre_duration": round(pre, 3),
            "post_duration": round(post, 3),
            "total_duration": round(pre + post, 3),
            "output_start": round(out_cursor, 3),
            "output_end": round(out_cursor + pre + post, 3),
            "is_finale": is_final,
            "skillshot": bool(k.get("skillshot")),
            "multi_kill_count": k.get("multi_kill_count", 1),
            "multi_kill": k.get("multi_kill_count", 1) >= 2,
            "camera": {"style": "push_in" if is_final else "orbit"},
            # AI fields filled by apply_ai_director()
            # critic fields filled by apply_critic_to_shared()
            # source_2d / source_3d filled by attach_sources_*()
            "source_2d": None,
            "source_3d": None,
        })
        out_cursor += pre + post

    return {
        "shots": shots,
        "music": {
            "start": segment["start"],
            "end": segment["end"],
            "duration": duration,
            "bpm": segment.get("bpm"),
            "beats": beats,
            "downbeats": segment.get("downbeats_in") or [],
            "climax_t": segment.get("climax_t"),
        },
        "config": cfg,
    }


def attach_sources_2d(plan, recording_files):
    """Fill source_2d for each shot from recording timeline.

    recording_files: dict or list of paths. If dict:
        {kill_id: recording_path}  (per-kill recording)
    If list: search for kill_recording_time within each file by
        matching duration windows (best-effort).
    """
    # Implementation depends on how recording files are organized.
    # For dor.gg folder: multiple recordings, need to find which
    # contains each kill.
    for shot in plan["shots"]:
        kill_rec = shot.get("kill_recording_time")
        if kill_rec is None:
            continue
        # Locate file containing kill_rec
        rec_file, offset = _locate_in_recordings(
            kill_rec, recording_files)
        if rec_file is None:
            continue
        ss = max(0.0, kill_rec - shot["pre_duration"] - offset)
        shot["source_2d"] = {
            "file": str(rec_file),
            "ss": round(ss, 3),
            "dur": shot["total_duration"],
        }


def attach_sources_3d(plan, replay_files):
    """Fill source_3d for each shot from game timeline."""
    for shot in plan["shots"]:
        kill_game = shot.get("kill_game_time")
        if kill_game is None:
            continue
        replay_file, offset = _locate_in_replays(
            kill_game, replay_files)
        if replay_file is None:
            continue
        ss = max(0.0, kill_game - shot["pre_duration"] - offset)
        shot["source_3d"] = {
            "replay": str(replay_file),
            "ss": round(ss, 3),
            "dur": shot["total_duration"],
        }


def _locate_in_recordings(kill_time, files):
    """Find which recording file contains kill_time.

    Returns (Path, offset_seconds) or (None, 0.0).
    """
    # User's dor.gg structure: assumes recording files are
    # sequential sections or one continuous file.
    # Placeholder: return first file with offset=0.
    if isinstance(files, dict):
        return files.get(kill_time, (None, 0.0))
    if files:
        return Path(files[0]), 0.0
    return None, 0.0


def _locate_in_replays(kill_time, files):
    """Similar to _locate_in_recordings but for replays.

    If dor.gg has multiple .rofl, each starts at game start
    (offset 0). One file typically contains all kills.
    """
    if isinstance(files, dict):
        return files.get(kill_time, (None, 0.0))
    if files:
        return Path(files[0]), 0.0
    return None, 0.0


def _select_kills(kills, pre, post, duration, beats, cfg):
    """Existing kill selection logic (from plan_shots)."""
    # Same scoring: skillshot +3, multi_kill +2, late +0.5
    shot_dur = _snap_duration(pre + post, beats)
    max_shots = max(1, int(duration // shot_dur))
    scored = []
    for k in kills:
        score = 0.0
        if k.get("skillshot"):
            score += 3.0
        mk = k.get("multi_kill_count", 1)
        if mk >= 2:
            score += 2.0 + 0.3 * (mk - 2)
        score += 0.5 * (k["time"] / max(duration, 1.0))
        scored.append((score, k))
    scored.sort(key=lambda x: (-x[0], x[1]["time"]))
    selected, last_t = [], -1e9
    for _, k in scored:
        if k["time"] - last_t < shot_dur * 0.8:
            continue
        selected.append(k)
        last_t = k["time"]
        if len(selected) >= max_shots:
            break
    selected.sort(key=lambda k: k["time"])
    return selected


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