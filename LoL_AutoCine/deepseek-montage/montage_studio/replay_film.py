"""Replay API 3D filming (fix92, minimal port of main-app method).

Main-app proven route only: quasi-dense linear sequence keys POSTed
once to /replay/sequence, then game-side /replay/recording with
enforceFrameRate=False.  No 60Hz live camera POST (rejected: jitter),
no invented /replay/play or {enable:..} recording schema (DeepSeek
web draft had those; not adopted).
"""
from __future__ import annotations
import json, math, os, ssl, time, urllib.request
from pathlib import Path

REPLAY_API = os.environ.get("MONTAGE_REPLAY_API", "https://127.0.0.1:2999")

class ReplayFilmError(RuntimeError):
    pass

def _http(method, path, payload=None, timeout=3.0):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{REPLAY_API}{path}", data=data,
        headers={"Content-Type": "application/json"}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=timeout) as r:
        raw = r.read(4_000_000)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}

def is_api_alive():
    try:
        pb = _http("GET", "/replay/playback", timeout=1.5)
        return isinstance(pb, dict) and isinstance(pb.get("length"), (int, float)) and pb["length"] > 0
    except Exception:
        return False

def build_recording_request(path, start, end, fps=60):
    start, end = float(start), float(end)
    if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end <= start:
        raise ValueError(f"録画区間が不正です: {start}..{end}")
    p = str(path)
    if os.name == "nt" or (len(p) > 2 and p[1] == ":"):
        p = p.replace("/", "\\")
    return {"recording": True, "codec": "webm", "startTime": start,
            "endTime": end, "enforceFrameRate": False,
            "lossless": False, "path": p, "framesPerSecond": int(fps)}

def _target_from_shot(shot, render=None):
    """Kill position -> 3D target (x, height, z).

    fix95 (real-machine evidence 2026-12-16): kill positions come from
    the match-v5 timeline in DOR matchDetail.json as {"x":..,"y":..}
    (map coordinates; y is the map's vertical axis = 3D z).  The old
    code required {"x","z"}, so it never matched, and silently fell
    back to wherever the replay camera happened to be (dragon/baron
    pit) -- filmed shots showed no kill scene at all.  Accept {x,y}
    and {x,z}; never fall back to the current camera position.
    """
    for ev in shot.get("events") or []:
        if not isinstance(ev, dict):
            continue
        p = ev.get("position")
        if isinstance(p, dict):
            x = p.get("x")
            z = p.get("z") if isinstance(p.get("z"), (int, float)) else p.get("y")
            if isinstance(x, (int, float)) and isinstance(z, (int, float)):
                return (float(x), 0.0, float(z))
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            return (float(p[0]), 0.0, float(p[1]))
    return None

def build_sequence(shot, target):
    """Preset keys (t,yaw,pitch,dist) + target -> sequence payload."""
    start, end = float(shot["start"]), float(shot["end"])
    keys = (shot.get("camera") or {}).get("scene_keyframes") or []
    if not keys:
        keys = [{"t": 0.0, "yaw": 0.0, "pitch": 35.0, "dist": 1100.0},
                {"t": end - start, "yaw": 6.0, "pitch": 32.0, "dist": 950.0}]
    # quasi-dense: decimate to ~0.15s, keep first/last
    step = max(1, int(round(0.15 / max(1e-6, (keys[1]["t"] - keys[0]["t"]) if len(keys) > 1 else 0.15))))
    picked = list(keys[::step])
    if picked[-1] is not keys[-1]:
        picked.append(keys[-1])
    pos, rot, fov = [], [], []
    tx, ty, tz = target
    for k in picked:
        t = start + float(k.get("t") or 0.0)
        yaw = math.radians(float(k.get("yaw") or 0.0))
        pitch = math.radians(max(20.0, min(72.0, float(k.get("pitch") or 35.0))))
        dist = max(950.0, float(k.get("dist") or 1100.0))
        horiz = dist * math.cos(pitch)
        # offset south of target, rotated by yaw (preset yaw is small orbit)
        dx = horiz * math.sin(yaw)
        dz = -horiz * math.cos(yaw)
        dy = dist * math.sin(pitch)
        pos.append({"time": round(t, 6), "blend": "linear",
                    "value": {"x": tx + dx, "y": ty + dy, "z": tz + dz}})
        rot.append({"time": round(t, 6), "blend": "linear", "value": {
            "x": math.degrees(math.atan2(-dx, -dz)),
            "y": max(20.0, min(72.0, math.degrees(math.atan2(dy, max(1.0, horiz))))),
            "z": 0.0}})
        fov.append({"time": round(t, 6), "blend": "linear", "value": 40.0})
    return {"cameraPosition": pos, "cameraRotation": rot, "fieldOfView": fov,
            "playbackSpeed": [{"time": round(start, 6), "value": 1.0, "blend": "linear"},
                              {"time": round(end, 6), "value": 1.0, "blend": "linear"}]}

def film_shot(shot, out_path, progress=print, timeout=None):
    """Film one shot from the currently-open replay. Returns path or raises.

    fix94 (real-machine evidence 2026-12-16): the old flow seeked to
    start with paused=True, unpaused, then POSTed recording.  The
    client then recorded 80s of realtime frames while match time
    stayed at startTime (file duration 80.2s for a 5.2s shot) and
    never reached endTime -> 81s timeout.  Main-app proven flow
    (live_capture._record_game_side_once + GameRecordingSession):
    clear the follow-camera selection (cameraMode="fps"), POST the
    sequence once, keep playback PLAYING (no seek-pause; the
    recording request's startTime/endTime drive the window), then
    POST /replay/recording.  While waiting, if playback is paused or
    recording currentTime does not advance, re-send play; abort
    early with diagnostics instead of burning the full timeout.
    """
    if not is_api_alive():
        raise ReplayFilmError("Replay API が起動していません。LoLでリプレイを開いてください")
    start, end = float(shot["start"]), float(shot["end"])
    dur = end - start
    timeout = timeout or (dur * 4 + 60)
    try:
        render = _http("GET", "/replay/render", timeout=2.0)
    except Exception:
        render = {}
    target = _target_from_shot(shot, render if isinstance(render, dict) else {})
    if target is None:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: キル位置が取れないため撮影しません"
            "（別場所を映すより停止。dor.ggフォルダーのmatchDetail.json"
            "があれば位置を補完できます）")
    progress(f"  [FILM] {shot.get('shot_id')} target=({target[0]:.0f},{target[2]:.0f})")
    out = Path(out_path); out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    seq = build_sequence(shot, target)
    # Detach follow camera so it cannot fight the sequence (fix63).
    try:
        _http("POST", "/replay/render",
              {"selectionName": "", "cameraAttached": False,
               "cameraMode": "fps"}, timeout=3.0)
    except Exception:
        pass
    _http("POST", "/replay/sequence", seq, timeout=5.0)
    # Playing, speed 1, NO seek: recording startTime drives window.
    _http("POST", "/replay/playback", {"paused": False, "speed": 1.0}, timeout=5.0)
    req = build_recording_request(str(out), start, end)
    try:
        _http("POST", "/replay/recording", req, timeout=5.0)
    except Exception:
        req = dict(req, codec="h264")
        _http("POST", "/replay/recording", req, timeout=5.0)
    progress(f"  [FILM] {shot.get('shot_id')} {start:.1f}..{end:.1f}s 撮影中...")
    deadline = time.monotonic() + timeout
    seen, last_size, stable = False, -1, 0
    last_cur, last_progress_at, nudges = None, time.monotonic(), 0
    while time.monotonic() < deadline:
        recording, cur = None, None
        try:
            st = _http("GET", "/replay/recording", timeout=2.0)
            if isinstance(st, dict):
                if isinstance(st.get("recording"), bool):
                    recording = st["recording"]
                if isinstance(st.get("currentTime"), (int, float)):
                    cur = float(st["currentTime"])
        except Exception:
            pass
        if recording:
            seen = True
        if cur is not None and (last_cur is None or cur > last_cur + 0.05):
            last_cur, last_progress_at = cur, time.monotonic()
        size = out.stat().st_size if out.exists() else -1
        stable = stable + 1 if size > 0 and size == last_size else 0
        last_size = size
        if size > 0 and ((recording is False and seen) or stable >= 4):
            break
        # Stuck (paused / currentTime frozen): re-send play a few
        # times, then fail fast with evidence instead of 81s.
        if seen and time.monotonic() - last_progress_at > 4.0:
            if nudges < 3:
                nudges += 1
                last_progress_at = time.monotonic()
                progress(f"  [FILM] {shot.get('shot_id')} 進行停止を検出"
                         f"（currentTime={cur}）再生を再送 {nudges}/3")
                try:
                    _http("POST", "/replay/playback",
                          {"paused": False, "speed": 1.0}, timeout=3.0)
                except Exception:
                    pass
            else:
                try: _http("POST", "/replay/recording", {"recording": False}, timeout=2.0)
                except Exception: pass
                try: out.unlink()
                except Exception: pass
                raise ReplayFilmError(
                    f"{shot.get('shot_id')}: 撮影が進行しません"
                    f"（currentTime={cur} start={start:.1f} end={end:.1f}）。"
                    "リプレイが再生中か確認してください")
        time.sleep(0.5)
    else:
        try: _http("POST", "/replay/recording", {"recording": False}, timeout=2.0)
        except Exception: pass
        try: out.unlink()
        except Exception: pass
        raise ReplayFilmError(f"{shot.get('shot_id')}: 撮影タイムアウト（{timeout:.0f}s）")
    try: _http("POST", "/replay/sequence", {}, timeout=2.0)
    except Exception: pass
    if not out.exists() or out.stat().st_size <= 0:
        raise ReplayFilmError(f"{shot.get('shot_id')}: 撮影ファイルができませんでした")
    progress(f"  [FILM] {shot.get('shot_id')} ok ({out.stat().st_size} bytes)")
    return str(out)

def resolve_rofl(replay_path, progress=print):
    """File .rofl, or folder -> gameId-matched .rofl (never silent latest
    when gameId known and unmatched). Returns path or None."""
    if not replay_path:
        return None
    p = Path(str(replay_path))
    if p.is_file() and p.suffix.lower() == ".rofl":
        return str(p)
    if p.is_dir():
        rofls = sorted(p.glob("*.rofl"), key=lambda x: x.stat().st_mtime, reverse=True)
        if not rofls:
            return None
        try:
            from .replay_detect import current_game_id, match_rofl
            gid = current_game_id()
            if gid:
                matched, basis = match_rofl([str(r) for r in rofls], gid)
                if matched:
                    progress(f"  [FILM] リプレイフォルダから gameId一致: {Path(matched).name}")
                    return matched
                progress("  [WARN] リプレイフォルダに再生中試合(gameId)と一致する.roflがありません")
                return None
        except Exception:
            pass
        progress(f"  [FILM] リプレイフォルダから最新候補（要確認）: {rofls[0].name}")
        return str(rofls[0])
    return None

def film_shot_safe(replay, ss, dur, keys=None, cfg=None, progress=print):
    """DeepSeek render_3d interface: film or return None (never raise).

    keys are camera_presets generate_preset_keys output; they are
    passed through as scene_keyframes for build_sequence.
    """
    import tempfile
    shot = {"shot_id": "deepseek-3d", "start": float(ss),
            "end": float(ss) + float(dur), "events": [],
            "camera": {"scene_keyframes": list(keys or [])}}
    out = Path(tempfile.mkdtemp(prefix="montage3d_")) / "shot.webm"
    try:
        return film_shot(shot, out, progress=progress)
    except Exception as exc:
        progress(f"  [FILM] failed: {exc}")
        return None
