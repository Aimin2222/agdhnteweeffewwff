"""Replay API 3D filming (fix92; fix97 tracking+HUD port).

fix97 (2026-12-16, Aimin: camera pointing nowhere / HUD visible):
the deepseek-montage port had dropped two main-app pieces that the
2026-12-15 19:50 Kalista diagnostics prove were in the good take --
(1) 2-pass trajectory sampling (fps-attach to protagonist and
victim, 143-166 samples/shot, focus = killer/victim blend near the
kill, analytic look-at every key, pitch floor 40deg), and
(2) HUD hide via interface*/healthBar* render flags with read-back
verification and restoration (main montage_studio/hud.py).
Without (1) the camera orbited the static kill point while the
champions moved; without (2) the full HUD stayed in frame.
Local AI never drove this: that diagnostics file records
ollama_presentation=False.  AI picks preset/presentation only;
tracking and HUD are rule-based, as in the main app.

Main-app proven route only: quasi-dense linear sequence keys POSTed
once to /replay/sequence, then game-side /replay/recording.
fix115: enforceFrameRate=True (montage_12 filmed only
9.5-18.8 effective fps with False+lossless vp9; video stream
ended 0.5-1.3s before the audio/format duration, causing
duplicate-frame judder and the 9.3s xfade shrink).  No 60Hz live camera POST (rejected: jitter),
no invented /replay/play or {enable:..} recording schema (DeepSeek
web draft had those; not adopted).
"""
from __future__ import annotations
import copy, hashlib, json, math, os, re, ssl, time
import urllib.error, urllib.request
from pathlib import Path

try:
    from .constants import PITCH_MAX_DEG, PITCH_MIN_DEG
except ImportError:  # direct script execution
    from constants import PITCH_MAX_DEG, PITCH_MIN_DEG  # noqa: F401

REPLAY_API = os.environ.get("MONTAGE_REPLAY_API", "https://127.0.0.1:2999")

class ReplayFilmError(RuntimeError):
    pass

def _http_raw(method, path, payload=None, timeout=3.0):
    """fix124: like _http but returns (status, body_text).

    The sequence POST response must be logged verbatim: an
    unrecognised blend spelling may be silently ignored or
    rejected, and only the response + candidate-count change
    can tell which.  HTTP error statuses are returned, not
    raised, so the caller can log and fall back."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{REPLAY_API}{path}", data=data,
        headers={"Content-Type": "application/json"}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(4_000_000).decode(
                "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4_000_000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return exc.code, body

def _http(method, path, payload=None, timeout=3.0):
    _status, raw = _http_raw(method, path, payload, timeout)
    if _status >= 400:
        raise urllib.error.HTTPError(
            f"{REPLAY_API}{path}", _status, raw[:200], None, None)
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

# fix123 separated experiment: recording-start offset for
# exactly ONE shot.  fix124 measured it on the live replay
# (montage_19 shot-004 window, 140 keys, 419 frames):
# offset 0 -> 87 candidates (all phase=1), diff_20hz_ratio
# 0.745; offset 8.3ms (half a 60fps frame) -> 0 candidates,
# ratio 0.041, reproduced on a second take (0 / 0.042) and
# on shot-001 (2 -> 0 candidates, ratio 0.540 -> 0.066).
# The foreign frame sits exactly on the key-boundary tick;
# sampling half a frame later misses it.  So 8.3ms is now
# the DEFAULT for every shot (env unset).  Setting
# MONTAGE_RECORD_OFFSET_MS restores the fix123 1-shot
# experiment semantics (that shot gets the env value --
# e.g. 25 or 0 -- other shots get 0), optionally with
# MONTAGE_RECORD_OFFSET_SHOT=<shot_id>.  Sequence keys stay
# on absolute time; only the recording window shifts.
_record_offset_used = False
DEFAULT_RECORD_OFFSET_S = 0.0083  # fix124 measured, see above

def _effective_record_offset_s(shot):
    """(offset_s, source) actually used for filming.

    Env unset -> fix124 default 8.3ms for every shot.
    Env set -> fix123 1-shot experiment (env value on the
    selected shot, 0 elsewhere), so A/B stays possible."""
    if os.environ.get("MONTAGE_RECORD_OFFSET_MS") is None:
        return DEFAULT_RECORD_OFFSET_S, "default_fix124"
    return _record_offset_s(shot), "experiment_env"

def _record_offset_s(shot):
    global _record_offset_used
    raw = os.environ.get("MONTAGE_RECORD_OFFSET_MS")
    if raw is None or _record_offset_used:
        return 0.0
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(ms) or ms == 0.0:
        return 0.0
    ms = max(-50.0, min(50.0, ms))
    want = os.environ.get("MONTAGE_RECORD_OFFSET_SHOT")
    if want and str(shot.get("shot_id")) != want:
        return 0.0
    _record_offset_used = True
    return ms / 1000.0

# fix124 separated experiment: sequence blend for exactly
# ONE shot.  Current behaviour sends "blend": "linear" on
# every camera key.  The smoothstep spelling is unverified
# ("smoothStep" camelCase is used in another code path,
# "SmoothStep" was suggested externally); a wrong spelling
# may be silently ignored, so the POST response is logged
# (see _post_sequence) and the verdict is the candidate
# count / phase distribution / 20Hz diff component change,
# never the POST alone.  Dense 0.05s keys with smoothstep
# would stop at every key boundary (20Hz pulsation risk),
# which is why this stays env-gated until measured.
# Enable: MONTAGE_BLEND=smoothStep (exact spelling is sent
# as given) and optionally MONTAGE_BLEND_SHOT=<shot_id>
# (default: first shot filmed in this process).  Default
# (env unset) = "linear" for every shot, unchanged.
# fix124 measured verdict (shot-004 window): "smoothStep"
# is a valid EasingType (POST 200, echoed) but candidates
# stayed 87/87 all phase=1 and diff_20hz_ratio worsened
# 0.745 -> 0.787; "SmoothStep" is rejected (POST 400,
# "not a valid EasingType enumeration value") and the
# linear retry filmed normally.  Blend is NOT the fix;
# the 8.3ms phase offset above is.  Env stays for A/B.
_blend_used = False
_BLEND_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

def _blend_for_shot(shot, progress=None):
    global _blend_used
    raw = os.environ.get("MONTAGE_BLEND")
    if raw is None or _blend_used:
        return "linear"
    blend = raw.strip()
    if not _BLEND_TOKEN.match(blend):
        if progress is not None:
            progress(f"  [BLEND-EXPERIMENT] "
                     f"{shot.get('shot_id')} "
                     f"invalid MONTAGE_BLEND={raw!r}; "
                     "using linear")
        return "linear"
    want = os.environ.get("MONTAGE_BLEND_SHOT")
    if want and str(shot.get("shot_id")) != want:
        return "linear"
    _blend_used = True
    if progress is not None:
        progress(f"  [BLEND-EXPERIMENT] {shot.get('shot_id')} "
                 f"blend={blend} experiment=1shot "
                 "(other shots stay linear; compare "
                 "candidates/phase/diff_20hz in "
                 "[RAW-GLITCH] log)")
    return blend

# fix124 separated experiment: static-camera diagnostic for
# exactly ONE shot (key/interpolation side vs recording/
# evaluation side).  All camera keys carry the middle key's
# pose, so the camera does not move while the scene does.
# Candidates disappearing => key/interpolation side;
# candidates remaining => recording/evaluation side.
# Enable: MONTAGE_STATIC_CAMERA=1 and optionally
# MONTAGE_STATIC_CAMERA_SHOT=<shot_id>.  Default off.
# fix124 measured: static shot-004 -> 0 candidates,
# diff_20hz_ratio 0.101 (vs 87 / 0.745 moving), so the
# foreign frame needs camera motion across key boundaries;
# recording alone does not produce it.
_static_camera_used = False

def _static_camera_for_shot(shot, progress=None):
    global _static_camera_used
    if os.environ.get("MONTAGE_STATIC_CAMERA") != "1" \
            or _static_camera_used:
        return False
    want = os.environ.get("MONTAGE_STATIC_CAMERA_SHOT")
    if want and str(shot.get("shot_id")) != want:
        return False
    _static_camera_used = True
    if progress is not None:
        progress(f"  [STATIC-CAMERA] {shot.get('shot_id')} "
                 "static=1 experiment=1shot (middle-key pose "
                 "on every key; compare candidates/phase/"
                 "diff_20hz in [RAW-GLITCH] log)")
    return True

def _post_sequence(seq, shot, progress=print):
    """POST /replay/sequence, logging status + response body.

    fix124: if the POST is rejected (HTTP >= 400, e.g. an
    unrecognised blend spelling), retry once with every
    blend forced to "linear" so filming still happens; the
    log records both responses, so the experiment verdict
    (accepted / rejected / silently ignored) stays numeric.
    Returns (status, body, blend_used)."""
    blend = "linear"
    try:
        blend = seq["cameraPosition"][0].get("blend", "linear")
    except Exception:
        pass
    status, body = _http_raw("POST", "/replay/sequence", seq,
                             timeout=5.0)
    progress(f"  [SEQUENCE] {shot.get('shot_id')} "
             f"blend={blend} post_status={status} "
             f"post_response={body.strip()[:500]!r}")
    if status >= 400 and blend != "linear":
        retry = copy.deepcopy(seq)
        for _track in retry.values():
            if isinstance(_track, list):
                for _key in _track:
                    if isinstance(_key, dict) and "blend" in _key:
                        _key["blend"] = "linear"
        status, body = _http_raw("POST", "/replay/sequence",
                                 retry, timeout=5.0)
        progress(f"  [SEQUENCE] {shot.get('shot_id')} "
                 f"blend={blend} rejected; linear retry "
                 f"post_status={status} "
                 f"post_response={body.strip()[:500]!r}")
        return status, body, "linear"
    return status, body, blend

def build_recording_request(path, start, end, fps=60):
    start, end = float(start), float(end)
    if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end <= start:
        raise ValueError(f"録画区間が不正です: {start}..{end}")
    p = str(path)
    if os.name == "nt" or (len(p) > 2 and p[1] == ":"):
        p = p.replace("/", "\\")
    # fix110: lossless capture.  Lossy webm (~4.6-5.7MB/5s) was
    # the first quality loss in the chain; the game-side recorder
    # supports lossless and every later encode starts from it.
    return {"recording": True, "codec": "webm", "startTime": start,
            "endTime": end, "enforceFrameRate": True,
            "lossless": True, "path": p, "framesPerSecond": int(fps)}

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
        if isinstance(p, (list, tuple)) and len(p) >= 3:
            # [x, height, z] 3D list only.  A 2-list is ambiguous
            # (map x,y vs 3D x,z) and filming the wrong place is
            # worse than stopping (fix110 coordinate guard).
            return (float(p[0]), float(p[1]), float(p[2]))
    return None

# --- fix97 HUD flags; fix161: HP bars ONLY (Aimin) ---
# healthBarChampions=True, every interface*/other flag False.
HUD_FLAGS = [
    "interfaceAll", "interfaceReplay", "interfaceScore",
    "interfaceScoreboard", "interfaceFrames", "interfaceMinimap",
    "interfaceTimeline", "interfaceChat", "interfaceTarget",
    "interfaceQuests", "interfaceAnnounce", "interfaceKillCallouts",
    "interfaceNeutralTimers",
    "healthBarChampions", "healthBarStructures", "healthBarWards",
    "healthBarPets", "healthBarMinions",
    "floatingText", "outlineSelect", "outlineHover",
]

def hud_hp_only_values():
    """fix161: champion HP bars only, rest of HUD hidden."""
    return {k: k == "healthBarChampions" for k in HUD_FLAGS}


def hud_hide_values():
    # Kept name for callers/tests; semantics are HP-only now.
    return hud_hp_only_values()

# fix236: filming-session HUD/nearClip state.  Every shot
# used to hide+verify+restore HUD and apply+restore
# nearClip (about 8 Replay API round trips per shot) even
# though the next shot immediately re-applied the same
# values.  Inside film_session() the values stay applied
# across shots; each shot still verifies by read-back and
# re-applies if the client reset them, and restoration
# happens once at session end (also on failure).  Outside
# a session the per-shot behaviour is unchanged.
_FILM_SESSION = {"depth": 0, "hud_saved": None,
                 "hud_applied": False, "clip_saved": None,
                 "clip_applied": False}


class film_session:
    """Context manager: one HUD/nearClip apply+restore for
    a whole filming loop instead of per shot (fix236)."""

    def __init__(self, progress=print):
        self.progress = progress

    def __enter__(self):
        _FILM_SESSION["depth"] += 1
        return self

    def __exit__(self, *exc):
        _FILM_SESSION["depth"] = max(
            0, _FILM_SESSION["depth"] - 1)
        if _FILM_SESSION["depth"] == 0:
            if _FILM_SESSION["clip_applied"]:
                _restore_near_clip_now(
                    _FILM_SESSION["clip_saved"],
                    self.progress)
            if _FILM_SESSION["hud_applied"]:
                _restore_hud_now(
                    _FILM_SESSION["hud_saved"],
                    self.progress)
            _FILM_SESSION.update(
                hud_saved=None, hud_applied=False,
                clip_saved=None, clip_applied=False)
        return False


def _hide_hud(progress=print):
    """Hide HUD, verify by read-back; return saved values or None.

    Saved covers every flag (unknown -> visible) so restoration is
    complete even from a partial render() dict (main fix26/48/53b).
    """
    if (_FILM_SESSION["depth"] > 0
            and _FILM_SESSION["hud_applied"]):
        # fix236: already hidden this session; verify by
        # read-back only, re-apply below if reset.
        try:
            state = _http("GET", "/replay/render",
                          timeout=2.0)
        except Exception:
            state = None
        want = hud_hide_values()
        wrong = [k for k in HUD_FLAGS
                 if isinstance(state, dict)
                 and isinstance(state.get(k), bool)
                 and state[k] is not want[k]]
        if isinstance(state, dict) and not wrong:
            return _FILM_SESSION["hud_saved"]
        progress("  [HUD] session HUD reset detected "
                 f"({wrong}); re-applying")
    try:
        before = _http("GET", "/replay/render", timeout=2.0)
    except Exception:
        before = {}
    if not isinstance(before, dict):
        before = {}
    saved = {k: before[k] if isinstance(before.get(k), bool) else True
             for k in HUD_FLAGS}
    want = hud_hide_values()
    for _attempt in range(2):
        try:
            _http("POST", "/replay/render", want, timeout=3.0)
            state = _http("GET", "/replay/render", timeout=2.0)
        except Exception as exc:
            progress(f"  [HUD] 非表示にできませんでした（{exc}）。そのまま撮影します")
            return saved  # write may have applied; still restore later
        wrong = [k for k in HUD_FLAGS
                 if isinstance(state, dict)
                 and isinstance(state.get(k), bool)
                 and state[k] is not want[k]]
        if not wrong:
            progress(
                "  [HUD] HP-bars-only readback "
                f"healthBarChampions={state.get('healthBarChampions')} "
                f"interfaceAll={state.get('interfaceAll')} "
                f"interfaceTarget={state.get('interfaceTarget')} "
                f"interfaceMinimap={state.get('interfaceMinimap')} "
                f"healthBarMinions={state.get('healthBarMinions')} "
                "verified")
            if _FILM_SESSION["depth"] > 0:
                if not _FILM_SESSION["hud_applied"]:
                    _FILM_SESSION["hud_saved"] = saved
                _FILM_SESSION["hud_applied"] = True
                return _FILM_SESSION["hud_saved"]
            return saved
    # fix98: HUD hide is mandatory (Aimin).  Filming with the HUD
    # in frame is the defect being fixed, so fail visibly instead
    # of silently producing HUD footage; saved rides the exception
    # so the caller can still restore.
    err = ReplayFilmError(
        f"HUDを消せませんでした（まだ表示中: {wrong}）。撮影を中止します")
    err.saved_hud = saved
    raise err

def _restore_hud(saved, progress=print):
    if (_FILM_SESSION["depth"] > 0
            and _FILM_SESSION["hud_applied"]
            and saved is _FILM_SESSION["hud_saved"]):
        return  # fix236: deferred to session end
    _restore_hud_now(saved, progress)


def _restore_hud_now(saved, progress=print):
    if not saved:
        return
    try:
        _http("POST", "/replay/render",
              {k: saved[k] if isinstance(saved.get(k), bool) else True
               for k in HUD_FLAGS}, timeout=3.0)
        progress("  [HUD] HUDを元に戻しました")
    except Exception as exc:
        progress(f"  [HUD] HUD復元に失敗しました（{exc}）")

# --- fix115: nearClip object-erase (lolnam-style, ported from
# main montage_studio/render_fx.py fix59: NEAR_CLIP_MODEST=300).
# Raising nearClip erases foreground geometry the camera sits
# inside (walls/terrain between camera and subject) without
# reaching the subject at filming distance 950+.  This is a
# safety/execution clamp, not a creative decision, so the value
# is program-side (AI-required fields stay presentation-only).
NEAR_CLIP_OBJECT_ERASE = 300.0
FAR_CLIP_MINIMUM = 6000.0

def near_clip_values(before):
    """Render values to send for object-erase, or {} if unsafe.

    Only when the client reports numeric nearClip/farClip (main
    app rule).  nearClip is raised to 300 when below it; a
    farClip under 6000 is raised so the backdrop is not clipped;
    a pair that would end with near>=far is dropped entirely."""
    if not isinstance(before, dict):
        return {}
    def _num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) \
            and math.isfinite(float(v))
    values = {}
    near, far = before.get("nearClip"), before.get("farClip")
    if _num(near) and 0.0 <= float(near) < NEAR_CLIP_OBJECT_ERASE:
        values["nearClip"] = NEAR_CLIP_OBJECT_ERASE
    if _num(far) and 0.0 < float(far) < FAR_CLIP_MINIMUM:
        values["farClip"] = FAR_CLIP_MINIMUM
    eff_near = values.get("nearClip", near)
    eff_far = values.get("farClip", far)
    if _num(eff_near) and _num(eff_far) \
            and not float(eff_near) < float(eff_far):
        return {}
    return values

def _apply_near_clip(progress=print):
    """Apply object-erase nearClip; return saved originals or {}."""
    if (_FILM_SESSION["depth"] > 0
            and _FILM_SESSION["clip_applied"]):
        return _FILM_SESSION["clip_saved"] or {}
    try:
        before = _http("GET", "/replay/render", timeout=2.0)
    except Exception:
        before = {}
    if not isinstance(before, dict):
        before = {}
    values = near_clip_values(before)
    if not values:
        progress("  [NEARCLIP] 適用なし"
                 f"（nearClip={before.get('nearClip')} "
                 f"farClip={before.get('farClip')}）")
        return {}
    saved = {k: before[k] for k in values if k in before}
    try:
        _http("POST", "/replay/render", values, timeout=3.0)
        state = _http("GET", "/replay/render", timeout=2.0)
    except Exception as exc:
        progress(f"  [NEARCLIP] 適用に失敗しました（{exc}）。そのまま撮影します")
        return saved
    got = {k: (state.get(k) if isinstance(state, dict) else None)
           for k in values}
    progress(f"  [NEARCLIP] オブジェクト消し適用 {values} "
             f"読み戻し={got} 元={saved}")
    if _FILM_SESSION["depth"] > 0 and saved:
        _FILM_SESSION["clip_saved"] = saved
        _FILM_SESSION["clip_applied"] = True
    return saved

def _restore_near_clip(saved, progress=print):
    if (_FILM_SESSION["depth"] > 0
            and _FILM_SESSION["clip_applied"]
            and saved is _FILM_SESSION["clip_saved"]):
        return  # fix236: deferred to session end
    _restore_near_clip_now(saved, progress)


def _restore_near_clip_now(saved, progress=print):
    if not saved:
        return
    try:
        _http("POST", "/replay/render", dict(saved), timeout=3.0)
        progress(f"  [NEARCLIP] 元に戻しました {saved}")
    except Exception as exc:
        progress(f"  [NEARCLIP] 復元に失敗しました（{exc}）")

def _probe_filmed_frames(path):
    """(frame_count, last_pts, effective_fps) of a filmed file.

    fix115 measurement: montage_12 shots held only 32-71 video
    packets (9.5-18.8 effective fps) while the container claimed
    60fps; that sparse capture is the judder source, so log it."""
    try:
        import subprocess as _sp
        r = _sp.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0",
             str(path)], capture_output=True, text=True, timeout=60)
        pts = [float(x) for x in (r.stdout or "").split()
               if x.replace(".", "", 1).replace("-", "", 1).isdigit()]
    except Exception:
        return None
    if not pts:
        return None
    span = max(pts) - min(pts)
    eff = (len(pts) - 1) / span if span > 0 and len(pts) > 1 else 0.0
    return len(pts), round(max(pts), 3), round(eff, 1)

def _probe_filmed_file(path):
    """fix236: (stream_str, frames) from ONE ffprobe.

    _record_sequence used to spawn two ffprobes per shot
    (stream info, then packet pts for effective fps);
    both are log/QA only, so one combined probe suffices.
    Falls back to the legacy pair on any failure."""
    try:
        import subprocess as _sp
        r = _sp.run(
            ["ffprobe", "-v", "quiet", "-select_streams",
             "v:0", "-show_entries",
             "stream=width,height,r_frame_rate,codec_name"
             ":packet=pts_time",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60)
        data = json.loads(r.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        probe = ",".join(str(st.get(k, "")) for k in (
            "width", "height", "r_frame_rate",
            "codec_name")).strip(",")
        pts = [float(p["pts_time"])
               for p in data.get("packets") or []
               if isinstance(p, dict)
               and p.get("pts_time") is not None]
        if not pts:
            return probe, None
        span = max(pts) - min(pts)
        eff = ((len(pts) - 1) / span
               if span > 0 and len(pts) > 1 else 0.0)
        return probe, (len(pts), round(max(pts), 3),
                       round(eff, 1))
    except Exception:
        return "", _probe_filmed_frames(path)


def _probe_chunk_info(path):
    """fix210: ffprobe dict for the pre-concat SAR/geometry
    assert (width/height/pix_fmt/fps/time_base/sar)."""
    try:
        import subprocess as _sp
        r = _sp.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-show_entries",
             "stream=width,height,pix_fmt,r_frame_rate,"
             "time_base,sample_aspect_ratio",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        fps = None
        rate = str(st.get("r_frame_rate") or "")
        if "/" in rate:
            num, den = rate.split("/", 1)
            if float(den or 0):
                fps = round(float(num) / float(den), 3)
        return {"width": st.get("width"),
                "height": st.get("height"),
                "pix_fmt": st.get("pix_fmt"),
                "fps": fps,
                "time_base": st.get("time_base"),
                "sar": st.get("sample_aspect_ratio")}
    except Exception:
        return None


# --- fix97: trajectory sampling (main live_capture/sequence_capture) ---
def _norm_name(name):
    return "".join(str(name or "").split("#")[0].split()).casefold()

_ROSTER_CACHE = None

def _live_roster():
    """norm(name) -> championName from the open replay, cached."""
    global _ROSTER_CACHE
    if _ROSTER_CACHE is not None:
        return _ROSTER_CACHE
    roster = {}
    try:
        rows = _http("GET", "/liveclientdata/playerlist", timeout=2.0)
    except Exception:
        rows = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        champ = str(r.get("championName") or "")
        if not champ:
            continue
        for key in ("riotIdGameName", "summonerName", "riotId",
                    "championName"):
            if r.get(key):
                roster[_norm_name(r[key])] = champ
    # fix117: never cache an empty roster.  A transient timeout on
    # the first playerlist GET (montage_14, 2026-12-20: killer
    # trajectory read timed out right after the long AI inference,
    # victim then sampled fine) must not poison champion-name
    # resolution for the whole run.
    if roster:
        _ROSTER_CACHE = roster
    return roster

def _is_transient_http_error(exc):
    """Replay API hiccup (timeout/reset), not a data problem.

    urllib raises URLError (an OSError) / TimeoutError for these.
    Execution-layer retry only: whether a one-sided trajectory is
    acceptable stays the AI's target_focus_fallback decision."""
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) \
        and not isinstance(exc, ReplayFilmError)

def _selection_candidates(name):
    """selectionName candidates: champion first (main-app rule), then name."""
    out = []
    champ = _live_roster().get(_norm_name(name))
    for cand in (champ, str(name or "").split("#")[0].strip()):
        if cand and cand not in out:
            out.append(cand)
    return out

def _vec3(value):
    if not isinstance(value, dict):
        return None
    try:
        xyz = tuple(float(value[k]) for k in ("x", "y", "z"))
    except Exception:
        return None
    return xyz if all(math.isfinite(v) for v in xyz) else None

# fix118: trajectory cache.  Sampling plays the window at 1x
# (~12s/shot); the same replay+name+window always yields the
# same track, so reuse across shots and runs.  Disk key includes
# the live replay length so a different match cannot collide;
# without a length only the in-process cache is used.
_TRAJ_CACHE = {}
_TRAJ_LENGTH = [None]

def _traj_cache_key(name, start, end):
    if os.environ.get("MONTAGE_DISABLE_TRAJ_CACHE"):
        return None
    try:
        pb = _http("GET", "/replay/playback", timeout=2.0)
        length = pb.get("length") if isinstance(pb, dict) else None
        length = (round(float(length), 3)
                  if isinstance(length, (int, float))
                  and length > 0 else False)
    except Exception:
        length = False
    if length != _TRAJ_LENGTH[0]:
        _TRAJ_CACHE.clear()  # different replay opened
        _TRAJ_LENGTH[0] = length
    if not _TRAJ_LENGTH[0]:
        return None
    payload = json.dumps(
        {"v": 1, "length": _TRAJ_LENGTH[0],
         "name": _norm_name(name),
         "start": round(float(start), 3),
         "end": round(float(end), 3)}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:24]

def _traj_disk_path(key):
    return (Path.home() / ".cache" / "montage_studio"
            / "trajectory_v1" / f"{key}.json")

def _traj_load(key, start, end):
    if key is None:
        return None
    hit = _TRAJ_CACHE.get(key)
    if hit is not None:
        return list(hit)
    try:
        data = json.loads(
            _traj_disk_path(key).read_text(encoding="utf-8"))
        samples = [(float(t), (float(x), float(y), float(z)))
                   for t, x, y, z in data["samples"]]
    except Exception:
        return None
    if len(samples) < 2 or samples[0][0] > start + 0.5 \
            or samples[-1][0] < end - 0.5:
        return None
    _TRAJ_CACHE[key] = samples
    return list(samples)

def _traj_store(key, samples):
    if key is None or len(samples) < 2:
        return
    _TRAJ_CACHE[key] = list(samples)
    try:
        path = _traj_disk_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"samples": [
            [t, pos[0], pos[1], pos[2]] for t, pos in samples]}),
            encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass

def _sample_trajectory_once(name, start, end, progress=print):
    """2-pass sampling: fps-attach to `name`, play start..end at 1x,
    record target = cameraPosition - selectionOffset (main-app
    sample_target_trajectory). Returns [(t, (x,y,z)), ...]."""
    start, end = float(start), float(end)
    if end <= start:
        raise ReplayFilmError(f"軌道サンプリング区間が不正です: {start}..{end}")
    # fix139: quantize the sampling window to a 1s grid
    # (expand, never shrink).  AI edit changes shifted
    # start/end by fractions of a second every run, so the
    # exact-window cache almost never hit for the
    # protagonist (~15s sampling per shot in montage_28).
    import math as _math
    qstart = float(_math.floor(start))
    qend = float(_math.ceil(end))
    _ckey = _traj_cache_key(name, qstart, qend)
    _cached = _traj_load(_ckey, qstart, qend)
    if _cached is not None:
        progress(f"  [FILM] {name} 軌道キャッシュ再利用"
                 f"（{len(_cached)}点）")
        return _cached
    start, end = qstart, qend
    candidates = _selection_candidates(name)
    if not candidates:
        raise ReplayFilmError(f"追従対象名がありません: {name!r}")
    last_err = None
    for selection in candidates:
        # fix117: retry transient Replay API timeouts.  montage_14
        # died on shot-001 because the first trajectory read after
        # ~8min of AI inference hit "The read operation timed out"
        # (2-3s HTTP timeouts, no retry) while the victim sampled
        # fine seconds later; AI fallback=raise then stopped the
        # whole montage over a hiccup.  Retrying the read is
        # execution, not a presentation decision.
        for attempt in range(3):
            try:
                _samples = _sample_with_selection(
                    selection, name, start, end)
                _span = max(0.1, end - start)
                if len(_samples) / _span < 2.0 and \
                        os.environ.get(
                            "MONTAGE_TRAJ_SPEED") != "1":
                    progress(
                        f"  [FILM] {name} 軌道密度不足"
                        f"（{len(_samples)}点/{_span:.1f}s）"
                        "1倍速で再サンプリング")
                    os.environ["MONTAGE_TRAJ_SPEED"] = "1"
                    try:
                        _samples = _sample_with_selection(
                            selection, name, start, end)
                    finally:
                        os.environ.pop(
                            "MONTAGE_TRAJ_SPEED", None)
                _traj_store(_ckey, _samples)
                return _samples
            except Exception as exc:
                last_err = exc
                if not _is_transient_http_error(exc) or attempt == 2:
                    break
                progress(f"  [FILM] {name} 軌道読み取り再試行"
                         f" {attempt + 2}/3（{exc}）")
                time.sleep(1.0 + attempt)
    raise ReplayFilmError(
        f"{name} の軌道を読めませんでした（{last_err}）")

_TRAJ_WARMED = [False]


def sample_trajectory(name, start, end, progress=print, side="other",
                      replay_id=""):
    """fix206: retry6+backoff around the legacy sampler (which
    already has fix117 transient retry + fix118/139 disk cache;
    that cache, keyed by replay length + quantized window, is
    kept instead of a second cache layer).  AI fallback choice
    unchanged.  MONTAGE_TRAJ_STABILIZE=0 restores legacy path.
    Deterministic input errors raise immediately, no retry."""
    start, end = float(start), float(end)
    if end <= start:
        raise ReplayFilmError(
            f"軌道サンプリング区間が不正です: {start}..{end}")
    if not str(name or "").strip():
        raise ReplayFilmError(f"追従対象名がありません: {name!r}")
    try:
        from .trajectory_stabilize import (
            sample_with_retry, stabilize_enabled)
    except Exception:
        return _sample_trajectory_once(name, start, end, progress)
    if not stabilize_enabled():
        return _sample_trajectory_once(name, start, end, progress)
    return sample_with_retry(
        lambda: _sample_trajectory_once(name, start, end, progress),
        side=side, name=name, progress=progress)


def preflight_trajectories(shots, progress=print, replay_id=""):
    """fix206: warm up + pre-sample/cache all shots before
    filming; failures counted, filming still proceeds per-shot,
    AI fallback semantics unchanged.  None when disabled."""
    try:
        from .trajectory_stabilize import (
            preflight, preflight_enabled, warm_up)
    except Exception:
        return None
    if not preflight_enabled():
        return None
    warm_up(_http, progress=progress)
    _TRAJ_WARMED[0] = True
    return preflight(
        shots,
        lambda name, s, e, side: sample_trajectory(
            name, s, e, progress, side=side, replay_id=replay_id),
        progress=progress)


def _sample_with_selection(selection, name, start, end):
    attached = False
    for _attempt in range(3):
        _http("POST", "/replay/render",
              {"selectionName": selection, "cameraMode": "fps",
               "cameraAttached": True,
               "selectionOffset": {"x": 0.0, "y": 0.0, "z": 0.0}},
              timeout=8.0)  # fix206: cold-API headroom
        time.sleep(0.25)
        state = _http("GET", "/replay/render", timeout=2.0)
        offset = _vec3(state.get("selectionOffset")) \
            if isinstance(state, dict) else None
        if (isinstance(state, dict)
                and state.get("cameraMode") == "fps"
                and state.get("cameraAttached") is True
                and _norm_name(state.get("selectionName")) in
                    {_norm_name(selection), _norm_name(name)}
                and offset is not None
                and math.sqrt(sum(v * v for v in offset)) <= 1.0
                and _vec3(state.get("cameraPosition")) is not None):
            attached = True
            break
    if not attached:
        raise ReplayFilmError(
            f"カメラ追従を確認できませんでした（selectionName={selection}）")
    # Seek, wait out seeking, then play 1x and poll (main api.seek).
    _http("POST", "/replay/playback", {"time": start}, timeout=3.0)
    seek_deadline = time.monotonic() + 6.0
    while time.monotonic() < seek_deadline:
        try:
            pb = _http("GET", "/replay/playback", timeout=2.0)
        except Exception as exc:
            if not _is_transient_http_error(exc):
                raise
            time.sleep(0.2)  # fix117: transient poll timeout
            continue
        if not (isinstance(pb, dict) and pb.get("seeking")):
            break
        time.sleep(0.05)
    # fix141: trajectory sampling at speed (default 4x,
    # MONTAGE_TRAJ_SPEED up to 8).  Density is validated by
    # the caller; too sparse -> 1x resample fallback.
    try:
        _traj_speed = float(os.environ.get(
            "MONTAGE_TRAJ_SPEED", "4"))
    except ValueError:
        _traj_speed = 4.0
    _traj_speed = max(1.0, min(8.0, _traj_speed))
    _http("POST", "/replay/playback",
          {"paused": False, "speed": _traj_speed}, timeout=3.0)
    samples = []
    deadline = time.monotonic() + \
        (end - start) / _traj_speed + 15.0
    poll_failures = 0
    try:
        while True:
            if time.monotonic() > deadline:
                raise ReplayFilmError(
                    f"軌道サンプリングがタイムアウトしました（{start:.1f}..{end:.1f}s）")
            try:
                pb = _http("GET", "/replay/playback", timeout=2.0)
                state = _http("GET", "/replay/render", timeout=2.0)
            except Exception as exc:
                # fix117: one slow poll must not discard the whole
                # trajectory; give up only on repeated failure
                # (deadline above still bounds the total wait).
                if not _is_transient_http_error(exc):
                    raise
                poll_failures += 1
                if poll_failures > 10:
                    raise
                time.sleep(0.2)
                continue
            poll_failures = 0
            t = pb.get("time") if isinstance(pb, dict) else None
            if not isinstance(t, (int, float)):
                raise ReplayFilmError("playback 応答に time がありません")
            cam = _vec3(state.get("cameraPosition")) \
                if isinstance(state, dict) else None
            off = _vec3(state.get("selectionOffset")) \
                if isinstance(state, dict) else None
            if cam is None or off is None:
                raise ReplayFilmError("render 応答にカメラ位置がありません")
            if not samples or t > samples[-1][0]:
                samples.append(
                    (float(t), tuple(c - o for c, o in zip(cam, off))))
            if t >= end:
                break
            time.sleep(0.02)
    finally:
        try:
            _http("POST", "/replay/playback",
                  {"paused": True, "speed": 1.0}, timeout=2.0)
        except Exception:
            pass
    if len(samples) < 2:
        raise ReplayFilmError(f"軌道サンプルが不足しています（{len(samples)}点）")
    return samples

def _interp_track(track, t):
    if t <= track[0][0]:
        return track[0][1]
    if t >= track[-1][0]:
        return track[-1][1]
    lo, hi = 0, len(track) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if track[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    t0, p0 = track[lo]
    t1, p1 = track[hi]
    u = 0.0 if t1 <= t0 else (t - t0) / (t1 - t0)
    return tuple(a + (b - a) * u for a, b in zip(p0, p1))

def blend_focus_track(killer_track, victim_track, kill_time,
                      mode="midpoint"):
    """Focus track by AI-chosen tracking target (fix98).

    midpoint (default): protagonist blended toward victim near
    the kill (diagnostics 2026-12-15 focus_weight 0.35-0.46,
    Gaussian peak 0.42).  protagonist: killer only.  victim:
    victim primary, blended toward killer near the kill so both
    stay in frame at the moment that matters.
    """
    if mode not in ("protagonist", "victim", "midpoint"):
        # fix110: tracking target is an AI decision; no midpoint
        # program default.
        raise ReplayFilmError(
            f"AIのcamera_track_targetが無い/不正です: {mode!r}"
            "（演出判断はAI必須）")
    if mode == "protagonist" or not victim_track:
        return list(killer_track)
    primary, secondary = ((victim_track, killer_track)
                          if mode == "victim"
                          else (killer_track, victim_track))
    out = []
    for t, pos in primary:
        if kill_time is not None:
            w = 0.42 * math.exp(-(((t - kill_time) / 1.0) ** 2))
            v = _interp_track(secondary, t)
            pos = tuple((1.0 - w) * a + w * b
                        for a, b in zip(pos, v))
        out.append((t, pos))
    # victim track only spans kill-2..+2.5; extend focus coverage
    # to the whole shot with the killer track outside that window
    # (clamped interp would freeze the focus at the window edge).
    if mode == "victim" and killer_track:
        lo, hi = victim_track[0][0], victim_track[-1][0]
        out = ([(t, pos) for t, pos in killer_track if t < lo]
               + out
               + [(t, pos) for t, pos in killer_track if t > hi])
    return out

def _smooth_points(points, radius=2, passes=2):
    """Zero-phase moving average (no lag; main focus smoothing idea)."""
    pts = list(points)
    for _ in range(passes):
        out = []
        for i in range(len(pts)):
            lo = max(0, i - radius)
            hi = min(len(pts), i + radius + 1)
            out.append(tuple(
                sum(p[a] for p in pts[lo:hi]) / (hi - lo)
                for a in range(3)))
        pts = out
    return pts


# --- fix100: two-shot framing guarantee (Aimin 2026-12-16:
# "そのキャラしか映ってない").  Root causes: FOV is fixed at
# 40deg here while the good 2026-12-15 take used FOV 55-60 at
# dist ~965-1217, so dist 950/FOV40 frames ~1.5x tighter;
# blend weight peaked at only 0.42 toward the victim and decayed
# away from the kill; protagonist mode did not even sample the
# victim.  AI still picks preset/angle/pitch/distance-mult/track
# emphasis, but the program guarantees BOTH champions fit:
# focus is a bounded weighted midpoint for the whole shot and
# distance is raised from the measured killer-victim separation.
TRACK_VICTIM_WEIGHT = {"protagonist": 0.38, "midpoint": 0.50,
                       "victim": 0.62}

def two_shot_focus(killer_pos, victim_pos, mode=None,
                   victim_weight=None):
    if mode not in TRACK_VICTIM_WEIGHT:
        raise ReplayFilmError(
            f"AIのcamera_track_targetが無い/不正です: {mode!r}"
            "（演出判断はAI必須）")
    w = TRACK_VICTIM_WEIGHT[mode]
    if victim_weight is not None:
        try:
            w = max(0.0, min(1.0, float(victim_weight)))
        except (TypeError, ValueError):
            pass
    return tuple((1.0 - w) * a + w * b
                 for a, b in zip(killer_pos, victim_pos))

def two_shot_distance(separation, preset_dist, close_up=False):
    """Distance floor so killer+victim both fit at FOV40.

    Matches the good take's framing: dist ~1100 at FOV57 needs
    ~1100*tan(28.5)/tan(20) ~= 1640 at FOV40 for the same width.
    Separation term widens further when the fight is spread out
    (ADC kills are typically 500-700 apart)."""
    sep = max(0.0, float(separation or 0.0))
    if close_up:
        # fix222/226: AI declared close-up (occupancy>=15%
        # or distance_mult<=0.95; fix226 lowered from 25/0.85
        # after montage_57 far/high orbit monotony); victim may leave
        # frame by AI judgment, floor only guards clipping.
        required = 950.0 + 0.35 * sep
        return max(float(preset_dist or 0.0),
                   min(1500.0, max(950.0, required)))
    required = 1250.0 + 0.65 * sep
    return max(float(preset_dist or 0.0),
               min(2300.0, max(1400.0, required)))

# fix222: 700 crushed AI low pitch (25deg->47deg). nearClip
# object-erase + absolute floor 250 guard terrain burial.
MIN_CAMERA_HEIGHT = 650.0  # units above focus
# fix119: absolute-Y floor.  Ground is ~0 in LoL world units
# (Aimin: ground 0 -> camera 1-2 above it); +250 keeps the
# camera itself out of terrain even when the focus sits low.
GROUND_Y = 0.0
MIN_CAMERA_ABS_Y = GROUND_Y + 250.0
PITCH_FLOOR_DEG = 25.0

def _clamp_min_height(horiz, dy, pitch_deg=None):
    """fix118/119 ground safety clamp (Aimin: keep the low
    camera, guarantee only the minimum height; looking up
    from below, move CLOSER instead of extending distance).
    Height is the real dy=dist*sin(pitch).  Low pitch (<32deg,
    looking-up structure): keep the AI distance and raise dy
    to the floor, which shortens horiz (camera moves closer
    and pitch rises) -- extending distance at low pitch only
    drives the camera into foreground terrain (montage_15).
    Higher pitch: extend along the AI ray first."""
    if dy >= MIN_CAMERA_HEIGHT:
        return horiz, dy, False
    dist = math.hypot(horiz, dy)
    if pitch_deg is not None and pitch_deg < 32.0 \
            and dist > MIN_CAMERA_HEIGHT:
        return (math.sqrt(dist * dist
                          - MIN_CAMERA_HEIGHT ** 2),
                MIN_CAMERA_HEIGHT, True)
    scale = MIN_CAMERA_HEIGHT / max(1.0, dy)
    if dist * scale <= 2600.0:
        return horiz * scale, MIN_CAMERA_HEIGHT, True
    return horiz, MIN_CAMERA_HEIGHT, True

def _lpf_zero_phase(values, dt, cutoff_hz=6.0):
    """fix119: forward-backward one-pole LPF (5-8Hz band).

    Dense keys stay dense (Aimin); only the high-frequency
    component that linear game-side blending turns into
    velocity steps / flicker is removed.  Zero phase: no lag,
    endpoints preserved by the two passes."""
    pts = [tuple(v) for v in values]
    if len(pts) < 5 or dt <= 0:
        return pts
    alpha = 1.0 - math.exp(-2.0 * math.pi * cutoff_hz * dt)
    def _pass(seq):
        out = [seq[0]]
        for v in seq[1:]:
            prev = out[-1]
            out.append(tuple(
                prev[a] + alpha * (v[a] - prev[a])
                for a in range(len(v))))
        return out
    out = pts
    for _ in range(2):  # two zero-phase passes, still 6Hz
        out = list(reversed(_pass(list(reversed(_pass(out))))))
    return out

# fix119 kinematics safety caps (janetto measured orbit
# median 2.1deg/s, cap 2.5deg/s).  Execution-layer physical
# limits only; the AI still chooses direction/framing.
# fix222: single source in camera_presets (no double cap
# at a different value); accel cap remains flicker guard.
try:
    from .camera_presets import (YAW_RATE_MAX,
        PITCH_RATE_MAX)
except Exception:  # direct-module import fallback
    YAW_RATE_MAX = 12.0
    PITCH_RATE_MAX = 8.0
ANGULAR_ACCEL_MAX = 60.0  # deg/s^2


def _rotation_caps():
    """fix229 (Aimin): rotation caps abolished by default
    (whip is >100deg/s; fix236 keyframe step is a 1-key
    jump).  MONTAGE_CAMERA_RATE_LIMIT=1 restores
    yaw12/pitch8/accel60 -- applied per jump segment, so
    even then it never ramps across an AI jump.  Ground-
    height and pitch-range safety clamps stay."""
    if os.environ.get("MONTAGE_CAMERA_RATE_LIMIT") == "1":
        return YAW_RATE_MAX, PITCH_RATE_MAX, ANGULAR_ACCEL_MAX
    return None, None, None

def _limit_kinematics(rot_vals, times):
    """Clamp yaw/pitch velocity+acceleration of dense keys.

    montage_15 shot-004 (no pulse effects) carried 28/50
    flicker jumps and shot-002 the largest frame diff:
    camera angular velocity steps, not pulse, dominate.
    Values are never rounded (quantisation steps flicker)."""
    if len(rot_vals) < 2:
        return list(rot_vals), 0
    yaw_cap, pitch_cap, accel_cap = _rotation_caps()
    if yaw_cap is None and pitch_cap is None:
        return [tuple(v) for v in rot_vals], 0
    out = [tuple(rot_vals[0])]
    vel = [0.0, 0.0]
    clamped = 0
    for i in range(1, len(rot_vals)):
        dt = max(1e-4, times[i] - times[i - 1])
        row = list(rot_vals[i])
        for a, rate_max in ((0, yaw_cap), (1, pitch_cap)):
            want = (row[a] - out[-1][a]) / dt
            dv = accel_cap * dt
            v = max(vel[a] - dv, min(vel[a] + dv, want))
            v = max(-rate_max, min(rate_max, v))
            if abs(v - want) > 1e-9:
                clamped += 1
            vel[a] = v
            row[a] = out[-1][a] + v * dt
        out.append(tuple(row))
    return out, clamped

def _smooth_key_values(values, radius=1, passes=2):
    """fix118 zero-phase smoothing of dense (0.05s) key values.

    Keys stay dense (Aimin: fine keys, no coarsening); only the
    high-frequency component that linear game-side blending
    turns into velocity steps is removed.  Endpoints are kept
    exact so shot framing at cut/kill does not drift."""
    pts = [tuple(v) for v in values]
    if len(pts) < 5:
        return pts
    first, last = pts[0], pts[-1]
    for _ in range(passes):
        out = []
        for i in range(len(pts)):
            lo = max(0, i - radius)
            hi = min(len(pts), i + radius + 1)
            out.append(tuple(
                sum(q[a] for q in pts[lo:hi]) / (hi - lo)
                for a in range(len(pts[0]))))
        pts = out
    pts[0], pts[-1] = first, last
    return pts

def _jump_segments(picked):
    """[(lo, hi, is_whip)] ranges split at jump boundaries.

    fix229: explicit-whip keys (0.15-0.5s continuous move)
    form their own segment and are never smoothed or
    kinematic-limited.  fix236: a keyframe-step key
    (jump_cut) starts a new normal segment, so smoothing/
    LPF/kinematics keep its pose exact as the segment
    endpoint and never ramp across the step; motion after
    the step smooths as before.  No jump -> one segment."""
    starts = [0]
    for i, k in enumerate(picked):
        if i > 0 and isinstance(k, dict) and (
                k.get("whip_start") or k.get("whip_end")
                or k.get("jump_cut")):
            starts.append(i)
    out = []
    for n, s in enumerate(starts):
        hi = starts[n + 1] if n + 1 < len(starts) \
            else len(picked)
        is_whip = any(
            isinstance(picked[i], dict)
            and picked[i].get("whip")
            for i in range(s, hi))
        out.append((s, hi, is_whip))
    return out


def _smooth_by_segment(values, segments):
    out = list(values)
    for lo, hi, is_whip in segments:
        if is_whip:
            continue  # exact whip keys, no smoothing
        out[lo:hi] = _smooth_key_values(values[lo:hi])
    return out


def build_sequence(shot, target, focus_track=None,
                   killer_track=None, victim_track=None,
                   progress=None):
    """Preset keys (t,yaw,pitch,dist) + target -> sequence payload."""
    start, end = float(shot["start"]), float(shot["end"])
    keys = (shot.get("camera") or {}).get("scene_keyframes") or []
    if not keys:
        keys = [{"t": 0.0, "yaw": 0.0, "pitch": 35.0, "dist": 1100.0},
                {"t": end - start, "yaw": 6.0, "pitch": 32.0, "dist": 950.0}]
    # fix111: denser keys (~0.05s) so linear blend between keys
    # approximates smooth motion (0.15s steps felt like fps drop).
    step = max(1, int(round(0.05 / max(1e-6, (keys[1]["t"] - keys[0]["t"]) if len(keys) > 1 else 0.05))))
    picked = list(keys[::step])
    if picked[-1] is not keys[-1]:
        picked.append(keys[-1])
    # fix229/236: AI jump boundary keys must survive
    # dense-key picking, with their predecessor: a whip
    # start/end or the keyframe-step key (jump_cut) plus
    # the last pre-jump key, or the move/step spreads over
    # the picking interval and turns back into a fast
    # continuous rotation instead of a frame skip.
    _jump_idx = [i for i, k in enumerate(keys)
                 if isinstance(k, dict) and (
                     k.get("whip_start") or k.get("whip_end")
                     or k.get("jump_cut"))]
    if _jump_idx:
        _keep = {id(k) for k in picked}
        for _i in _jump_idx:
            for _j in (_i - 1, _i):
                if 0 <= _j < len(keys) \
                        and id(keys[_j]) not in _keep:
                    picked.append(keys[_j])
                    _keep.add(id(keys[_j]))
        picked.sort(key=lambda k: float(k.get("t") or 0.0))
    pos, rot, fov = [], [], []
    _height_clamps = []
    # fix124: env-gated 1-shot blend experiment (default
    # "linear", unchanged).  playbackSpeed keeps "linear"
    # below so only the camera keys are the variable.
    _blend = _blend_for_shot(shot, progress)
    # fix97: focus follows the sampled protagonist/victim track
    # (smoothed, zero-phase); static kill point only as fallback.
    focuses = []
    dist_floors = []
    track_mode = shot.get("ai_camera_track_target")
    if (killer_track and victim_track) and \
            track_mode not in TRACK_VICTIM_WEIGHT:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: AIのcamera_track_targetが"
            "無い/不正なため撮影しません（演出判断はAI必須）")
    for k in picked:
        t = start + float(k.get("t") or 0.0)
        if killer_track and victim_track:
            kp = _interp_track(killer_track, t)
            vp = _interp_track(victim_track, t)
            _tf = shot.get("ai_target_focus") or {}
            focuses.append(two_shot_focus(
                kp, vp, track_mode,
                victim_weight=_tf.get("victim")
                if isinstance(_tf, dict) else None))
            sep = math.hypot(kp[0] - vp[0], kp[2] - vp[2])
            _occ = shot.get(
                "ai_subject_occupancy_target_pct")
            _dm = shot.get("ai_camera_distance_mult")
            _close = bool(
                (_occ is not None and not shot.get(
                    "ai_subject_occupancy_derived")
                 and float(_occ) >= 15.0)
                or (_dm is not None and float(_dm) <= 0.95))
            dist_floors.append(two_shot_distance(
                sep, 0.0, close_up=_close))
        else:
            focuses.append(_interp_track(focus_track, t)
                           if focus_track else target)
            dist_floors.append(0.0)
    if focus_track or (killer_track and victim_track):
        focuses = _smooth_points(focuses)
    if any(dist_floors):
        # smooth the distance floor too: no sudden pull-back jumps
        dist_floors = [p[0] for p in _smooth_points(
            [(d, 0.0, 0.0) for d in dist_floors])]
    for k, (tx, ty, tz), dist_floor in zip(picked, focuses, dist_floors):
        t = start + float(k.get("t") or 0.0)
        yaw = math.radians(float(k.get("yaw") or 0.0))
        # fix115: pitch floor 25deg (was 40; nearClip object-erase
        # now guards foreground geometry, so low angles are safe).
        # Min height: dist>=950 & pitch>=25 -> dy>=401 units.
        pitch = math.radians(max(PITCH_MIN_DEG, min(
            PITCH_MAX_DEG, float(k.get("pitch") or 40.0))))
        dist = max(950.0, dist_floor, float(k.get("dist") or 1100.0))
        horiz = dist * math.cos(pitch)
        dy = dist * math.sin(pitch)
        horiz, dy, _raised = _clamp_min_height(
            horiz, dy, pitch_deg=math.degrees(pitch))
        if _raised:
            _height_clamps.append(round(dy))
        # offset south of target, rotated by yaw (preset yaw is small orbit)
        dx = horiz * math.sin(yaw)
        dz = -horiz * math.cos(yaw)
        pos.append({"time": round(t, 6), "blend": _blend,
                    "value": {"x": tx + dx, "y": ty + dy, "z": tz + dz}})
        rot.append({"time": round(t, 6), "blend": _blend, "value": {
            "x": math.degrees(math.atan2(-dx, -dz)),
            "y": max(PITCH_MIN_DEG, min(PITCH_MAX_DEG,
                math.degrees(math.atan2(dy, max(1.0, horiz))))),
            "z": 0.0}})
        fov.append({"time": round(t, 6), "blend": _blend, "value": 40.0})
    # fix118: smooth dense keys (count unchanged) + deadband so
    # sub-unit jitter is not sent as motion; then re-derive
    # rotation pitch from the smoothed geometry for consistency.
    _segments = _jump_segments(picked)
    _pos_vals = _smooth_by_segment(
        [(e["value"]["x"], e["value"]["y"], e["value"]["z"])
         for e in pos], _segments)
    _seg_starts = {lo for lo, _hi, _w in _segments}
    for i in range(1, len(_pos_vals)):
        if i in _seg_starts:
            continue  # fix229/236: never merge across a jump
        if math.dist(_pos_vals[i], _pos_vals[i - 1]) < 0.5:
            _pos_vals[i] = _pos_vals[i - 1]
    for entry, (x, y, z), (_fx, _fy, _fz) in zip(
            pos, _pos_vals, focuses):
        # smoothing must not undo the height guarantee
        # fix119: absolute-Y floor as well as focus-relative
        y = max(y, _fy + MIN_CAMERA_HEIGHT, MIN_CAMERA_ABS_Y)
        entry["value"] = {"x": x, "y": y, "z": z}
    _rot_vals = []
    for e in rot:
        v = e["value"]
        yaw_deg = v["x"]
        if _rot_vals:  # unwrap yaw across +-180
            prev = _rot_vals[-1][0]
            while yaw_deg - prev > 180.0:
                yaw_deg -= 360.0
            while yaw_deg - prev < -180.0:
                yaw_deg += 360.0
        _rot_vals.append((yaw_deg, v["y"], v["z"]))
    _rot_vals = _smooth_by_segment(_rot_vals, _segments)
    # fix119: LPF 6Hz + velocity/acceleration caps on the
    # dense rotation keys (count unchanged, no rounding).
    # fix229/236: per jump segment, so the caps reset at
    # an AI-declared jump instead of ramping across it.
    _times = [e["time"] for e in rot]
    _kin_clamped = 0
    for _lo, _hi, _is_whip in _segments:
        if _is_whip:
            continue  # exact whip keys
        _seg_times = _times[_lo:_hi]
        _dt = ((_seg_times[1] - _seg_times[0])
               if len(_seg_times) > 1 else 0.05)
        _seg = _lpf_zero_phase(_rot_vals[_lo:_hi], _dt, 6.0)
        _seg, _clamped = _limit_kinematics(_seg, _seg_times)
        _kin_clamped += _clamped
        _rot_vals[_lo:_hi] = _seg
    for entry, (x, y, z) in zip(rot, _rot_vals):
        entry["value"] = {"x": x, "y": max(
            PITCH_MIN_DEG, min(PITCH_MAX_DEG, y)),
                          "z": z}
    if progress is not None:
        _abs_ys = [e["value"]["y"] for e in pos]
        _focus_ys = [f[1] for f in focuses]
        progress(f"  [FILM] {shot.get('shot_id')} keys={len(pos)}"
                 f" height_clamp={len(_height_clamps)}/{len(pos)}"
                 f" min_height={MIN_CAMERA_HEIGHT:.0f}"
                 f" abs_y_min={min(_abs_ys):.0f}"
                 f" focus_y={min(_focus_ys):.0f}.."
                 f"{max(_focus_ys):.0f}"
                 f" kin_clamp={_kin_clamped}")
        # fix229/236: intentional jumps, recorded so an
        # angle switch in the video can be told apart from
        # foreign-frame flicker (defect): [CAM-JUMP] is the
        # keyframe step (default cut / blur / flash),
        # [CAM-WHIP] only an explicit continuous whip.
        for _lo, _hi, _is_whip in _segments:
            if _is_whip:
                progress(
                    f"  [CAM-WHIP] {shot.get('shot_id')} "
                    f"transition=whip "
                    f"at_rel={float(picked[_lo].get('t') or 0.0):.3f}s "
                    f"abs={_times[_lo]:.3f}s "
                    f"yaw={_rot_vals[_lo - 1][0]:.1f}->"
                    f"{_rot_vals[_hi - 1][0]:.1f} "
                    f"pitch={_rot_vals[_lo - 1][1]:.1f}->"
                    f"{_rot_vals[_hi - 1][1]:.1f}")
            elif _lo > 0 and isinstance(picked[_lo], dict) \
                    and picked[_lo].get("jump_cut"):
                progress(
                    f"  [CAM-JUMP] {shot.get('shot_id')} "
                    f"transition="
                    f"{picked[_lo].get('cam_jump') or 'cut'} "
                    f"at_rel={float(picked[_lo].get('t') or 0.0):.3f}s "
                    f"abs={_times[_lo]:.3f}s "
                    f"yaw={_rot_vals[_lo - 1][0]:.1f}->"
                    f"{_rot_vals[_lo][0]:.1f} "
                    f"pitch={_rot_vals[_lo - 1][1]:.1f}->"
                    f"{_rot_vals[_lo][1]:.1f} "
                    f"step=1key intentional_keyframe_skip")
    # fix124: env-gated 1-shot static-camera diagnostic
    # (default off).  Middle-key pose on every key; times and
    # blend are untouched so only camera motion is removed.
    if _static_camera_for_shot(shot, progress) and pos:
        _mid = len(pos) // 2
        for _seq in (pos, rot, fov):
            _pose = copy.deepcopy(_seq[_mid]["value"])
            for _entry in _seq:
                _entry["value"] = copy.deepcopy(_pose)
    # fix121: hold keys just outside the recording window so
    # interpolation at the first/last recorded frame has a
    # same-pose neighbour (key-boundary foreign-frame guard).
    for _seq in (pos, rot, fov):
        if _seq:
            _first = dict(_seq[0]); _first["time"] = round(start - 0.1, 6)
            _last = dict(_seq[-1]); _last["time"] = round(end + 0.1, 6)
            _seq.insert(0, _first); _seq.append(_last)
    return {"cameraPosition": pos, "cameraRotation": rot, "fieldOfView": fov,
            "playbackSpeed": [{"time": round(start, 6), "value": 1.0, "blend": "linear"},
                              {"time": round(end, 6), "value": 1.0, "blend": "linear"}]}

def _target_focus_weights(shot):
    """AI-chosen killer/victim blend for the kill target (fix108).

    Presentation is decided by the local AI director; the program
    only clamps.  shot["ai_target_focus"] = {"killer": w, "victim": w}
    from the director JSON.  Missing/invalid -> 0.7/0.3 default
    (technical default only, not a creative decision)."""
    tf = shot.get("ai_target_focus")
    if isinstance(tf, dict):
        try:
            kw = float(tf.get("killer")); vw = float(tf.get("victim"))
        except (TypeError, ValueError):
            kw = vw = None
        if kw is not None and vw is not None and kw >= 0 and vw >= 0 \
                and (kw + vw) > 0:
            total = kw + vw
            return kw / total, vw / total
    # fix108: no creative default.  Missing/invalid AI output is an
    # AI failure -> error stop (AI-required, fix105).
    raise ReplayFilmError(
        f"{shot.get('shot_id')}: AIのtarget_focusが無い/不正なため"
        "撮影しません（演出判断はAI必須）")


def _build_kill_context(shot, progress=print):
    """Sample killer/victim trajectories ONCE and derive the target.

    fix108 (real-machine error 2026-12-19): a replay with no matching
    dor.gg folder has kills with no position (Live Client eventdata
    carries none), so film_shot raised before trajectory sampling --
    even though the trajectories themselves give the kill position.
    Order now: sample trajectories first, derive the target from the
    kill-time positions (AI target_focus weights), and raise only
    when neither trajectory nor event position is available (the
    "stop rather than film the wrong place" safety rule is kept).
    Returns dict(target, focus_track, killer_track, victim_track,
    target_source)."""
    start, end = float(shot["start"]), float(shot["end"])
    # fix116: capture passes of the same kill share trajectory
    # sampling (12s/shot); cache on the shot dict.
    _cache = shot.get("_kill_context_cache")
    if isinstance(_cache, dict) and _cache.get("start") == start \
            and _cache.get("end") == end:
        return _cache["ctx"]
    kill_ev = next((e for e in (shot.get("events") or [])
                    if isinstance(e, dict) and e.get("killer")), None)
    killer_track = victim_track = None
    kill_time = None
    if kill_ev:
        killer, victim = kill_ev.get("killer"), kill_ev.get("victim")
        kt = kill_ev.get("time")
        kill_time = float(kt) if isinstance(kt, (int, float)) \
            else shot.get("anchor_time")
        if not _TRAJ_WARMED[0]:  # fix206: cold API warm-up once
            _TRAJ_WARMED[0] = True
            try:
                from .trajectory_stabilize import (
                    stabilize_enabled, warm_up)
                if stabilize_enabled():
                    warm_up(_http, progress=progress)
            except Exception:
                pass
        try:
            progress(f"  [FILM] {shot.get('shot_id')} 主人公（{killer}）の軌道を読み取ります")
            killer_track = sample_trajectory(
                killer, start, end, progress, side="killer",
                replay_id=str(shot.get("replay_id") or ""))
        except Exception as exc:
            progress(f"  [WARN] [FILM] {shot.get('shot_id')} 主人公（{killer}）の軌道を読めませんでした（{exc}）")
        if victim and kill_time is not None:
            try:
                victim_track = sample_trajectory(
                    victim, start, min(end, kill_time + 2.5), progress,
                    side="victim",
                    replay_id=str(shot.get("replay_id") or ""))
            except Exception as exc:
                progress(f"  [FILM] 被害者（{victim}）の軌道を読めませんでした（{exc}）")
    target = _target_from_shot(shot)
    source = "event_position" if target is not None else None
    if target is None and kill_time is not None:
        kw, vw = _target_focus_weights(shot)
        kpos = _interp_track(killer_track, kill_time) if killer_track else None
        vpos = _interp_track(victim_track, kill_time) if victim_track else None
        if kpos is not None and vpos is not None:
            target = tuple(kw * a + vw * b for a, b in zip(kpos, vpos))
            source = "trajectory_two_shot"
        elif kpos is not None or vpos is not None:
            # fix108: one-sided data -> AI-chosen fallback only.
            # fix117: the AI may give an ordered priority list;
            # execute it in the AI's own order (single string is
            # the one-element case).  Diagnostic first so the log
            # always says which side failed and with how many
            # samples (montage_14: killer timeout, victim OK).
            progress(f"  [FILM] {shot.get('shot_id')} 軌道診断: "
                     f"killer={len(killer_track) if killer_track else 0}点 "
                     f"victim={len(victim_track) if victim_track else 0}点 "
                     f"kill_time={kill_time}")
            fb = shot.get("ai_target_focus_fallback")
            order = fb if isinstance(fb, list) else [fb]
            for choice in order:
                if choice == "killer_only" and kpos is not None:
                    target = tuple(kpos)
                    source = "trajectory_killer"
                    break
                if choice == "victim_only" and vpos is not None:
                    target = tuple(vpos)
                    source = "trajectory_victim"
                    break
                if choice == "raise":
                    raise ReplayFilmError(
                        f"{shot.get('shot_id')}: 軌道が片方しか取れず、"
                        "AI指定のtarget_focus_fallback=raiseのため停止します")
            if target is None:
                raise ReplayFilmError(
                    f"{shot.get('shot_id')}: 軌道が片方しか取れず、"
                    "AIのtarget_focus_fallbackが無い/不正/取得側と"
                    "不一致のため撮影しません（代替動作もAI必須）")
    if target is None:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: キル位置が取れないため撮影しません"
            "（別場所を映すより停止。dor.ggフォルダーのmatchDetail.json"
            "があれば位置を補完できます）")
    target = (float(target[0]), float(target[1]), float(target[2]))
    focus_track = None
    if killer_track:
        track_mode = shot.get("ai_camera_track_target")
        if track_mode not in TRACK_VICTIM_WEIGHT:
            raise ReplayFilmError(
                f"{shot.get('shot_id')}: AIのcamera_track_targetが"
                "無い/不正なため撮影しません（演出判断はAI必須）")
        focus_track = blend_focus_track(
            killer_track, victim_track, kill_time, mode=track_mode)
        progress(f"  [FILM] {shot.get('shot_id')} 追従対象={track_mode} 軌道 {len(killer_track)}点"
                 + (f"＋被害者{len(victim_track)}点（主人公＋被害者の2人が入る構図）"
                    if victim_track else "（主人公中心）"))
    elif victim_track:
        focus_track = list(victim_track)
    progress(f"  [FILM] {shot.get('shot_id')} target=({target[0]:.0f},{target[2]:.0f}) source={source}")
    ctx = {"target": target, "focus_track": focus_track,
           "killer_track": killer_track,
           "victim_track": victim_track,
           "target_source": source}
    shot["_kill_context_cache"] = {
        "start": start, "end": end, "ctx": ctx}
    return ctx


def _wall_at_game_time(samples, game_t):
    """Interpolate wall-clock time when replay time == game_t
    from (wall, game_time) anchor samples; None if unbracketed."""
    prev = None
    for wall, gt in samples or []:
        if prev is not None and prev[1] <= game_t <= gt \
                and gt > prev[1]:
            u = (game_t - prev[1]) / (gt - prev[1])
            return prev[0] + u * (wall - prev[0])
        prev = (wall, gt)
    return None


def _wall_at_game_time_recover(samples, game_t,
                               max_extrapolate_game_s=2.0):
    """fix172: anchor recovery for anchorless shots.

    montage_40 muted 2/8 shots because the segment start
    (or end) fell outside the sampled anchor range (first
    poll already past the start, or polling stopped before
    the end), so _wall_at_game_time returned None.  Recover
    by extrapolating with the local wall/game slope from
    the nearest two distinct samples, but only within
    max_extrapolate_game_s of game time and a sane slope
    (0.2..10 wall s per game s; filming runs slower than
    realtime, ~3x in montage_40).  Beyond that the anchor
    stays missing and the shot is muted rather than
    shipping audibly out-of-sync game audio.
    Returns (wall, extrapolated_game_s) or (None, None);
    extrapolated_game_s is 0.0 for plain interpolation."""
    wall = _wall_at_game_time(samples, game_t)
    if wall is not None:
        return wall, 0.0
    pts = [(float(w), float(g)) for w, g in (samples or [])
           if isinstance(w, (int, float))
           and isinstance(g, (int, float))]
    if len(pts) < 2:
        return None, None
    if game_t < pts[0][1]:
        w0, g0 = pts[0]
        w1 = g1 = None
        for w, g in pts[1:]:
            if g > g0:
                w1, g1 = w, g
                break
        if g1 is None:
            return None, None
        dist = g0 - game_t
        slope = (w1 - w0) / (g1 - g0)
        if dist > max_extrapolate_game_s or \
                not (0.2 <= slope <= 10.0):
            return None, None
        return w0 - dist * slope, round(dist, 3)
    if game_t > pts[-1][1]:
        w1, g1 = pts[-1]
        w0 = g0 = None
        for w, g in reversed(pts[:-1]):
            if g < g1:
                w0, g0 = w, g
                break
        if g0 is None:
            return None, None
        dist = game_t - g1
        slope = (w1 - w0) / (g1 - g0)
        if dist > max_extrapolate_game_s or \
                not (0.2 <= slope <= 10.0):
            return None, None
        return w1 + dist * slope, round(dist, 3)
    return None, None


def _mux_game_audio(out, wav_path, progress):
    """Mux captured LoL audio into the filmed clip (video copy,
    opus audio for webm / aac otherwise).  Returns True on
    success; failure keeps the video-only clip (logged)."""
    import shutil
    import subprocess as _sp
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    tmp_out = out.with_name(out.stem + "_ga" + out.suffix)
    codec = "libopus" if out.suffix.lower() == ".webm" else "aac"
    try:
        r = _sp.run(
            [ffmpeg, "-y", "-hide_banner", "-nostats",
             "-i", str(out), "-i", str(wav_path),
             "-map", "0:v:0", "-map", "1:a:0",
             "-c:v", "copy", "-c:a", codec, "-b:a", "160k",
             "-shortest", str(tmp_out)],
            capture_output=True, text=True, timeout=120)
        if r.returncode != 0 or not tmp_out.exists() \
                or tmp_out.stat().st_size <= 1000:
            progress(
                f"  [GAME_AUDIO] mux failed rc={r.returncode} "
                f"{(r.stderr or '')[-300:]}")
            return False
        tmp_out.replace(out)
        return True
    except Exception as exc:
        progress(f"  [GAME_AUDIO] mux failed: {exc}")
        return False


def _film_shot_once(shot, out_path, progress=print, timeout=None):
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
    # fix150: lossless VP9 enforceFrameRate filming runs ~5-7x
    # segment duration in wall time (m32/m33 evidence: 4.5s shot
    # = 28-35s wall), and parallel prerenders can slow it more.
    # dur*4+60 gave the longest shot (7.39s) only 90s and it
    # timed out.  Base budget dur*8+60; the wait loop extends
    # further while currentTime is actually advancing.
    timeout = timeout or (dur * 8 + 60)
    ctx = _build_kill_context(shot, progress)
    target = ctx["target"]
    focus_track = ctx["focus_track"]
    killer_track = ctx["killer_track"]
    victim_track = ctx["victim_track"]
    out = Path(out_path); out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        # fix173: a locked cache file (montage_42 shot-002,
        # WinError 32, previous run/LoL still holding it)
        # must not kill the generation.  Retry briefly,
        # then film to an alternate name.
        for _try in range(5):
            try:
                out.unlink()
                break
            except PermissionError:
                time.sleep(1.0)
        else:
            alt = out.with_name(
                out.stem + f"_r{int(time.time())}"
                + out.suffix)
            progress(
                f"  [FILM] cache file locked, filming to "
                f"{alt.name} instead of {out.name}")
            out = alt
    seq = build_sequence(shot, target, focus_track=focus_track,
                         killer_track=killer_track,
                         victim_track=victim_track,
                         progress=progress)
    try:
        saved_hud = _hide_hud(progress)
    except ReplayFilmError as exc:
        _restore_hud(getattr(exc, "saved_hud", None), progress)
        raise
    saved_clip = _apply_near_clip(progress)
    try:
        return _record_sequence(shot, out, seq, start, end, timeout, progress)
    finally:
        _restore_near_clip(saved_clip, progress)
        _restore_hud(saved_hud, progress)

def film_shot(shot, out_path, progress=print, timeout=None):
    """fix176: chunked filming for long segments.

    Lossless VP9 recording of >~12s segments repeatedly
    never produced a file (montage_41 shot-005 14.6s,
    montage_42 shot-005 13.4s / shot-009 12.4s, all
    attempts, file size=-1 after recording done), while
    <=~7s segments film reliably.  Split segments longer
    than 8s into <=6.5s chunks filmed with the same
    camera sequence, then concat-copy them (same codec
    params) and extract the joined game audio as the
    segment source.  Short segments take the original
    single-shot path unchanged."""
    start, end = float(shot["start"]), float(shot["end"])
    dur = end - start
    if dur <= 8.0:
        return _film_shot_once(shot, out_path, progress,
                               timeout)
    import copy as _copy
    import shutil as _sh
    import subprocess as _sp
    n = int(dur // 6.5) + 1
    bounds = [start + dur * i / n for i in range(n + 1)]
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    chunk_paths = []
    diags = []
    progress(
        f"  [FILM-CHUNK] {shot.get('shot_id')} segment "
        f"{dur:.1f}s split into {n} chunks "
        f"({dur / n:.1f}s each)")
    # fix207: build the kill context ONCE from the original
    # segment and share it across chunks.  Per-chunk rebuild
    # inverted the victim sampling window for chunks starting
    # after kill+2.5s (montage_49 attempt4 shot-003 chunk3:
    # start 1087.533 > kill+2.5 1083.937, victim 0 points every
    # retry, AI raise abort).  Same target/focus as single-shot
    # filming is also the correct camera continuity.
    # MONTAGE_CHUNK_SHARED_CTX=0 restores per-chunk rebuild.
    # fix210: shared kill context is mandatory for chunked
    # filming; the old per-chunk rebuild opt-out is removed
    # (attempt4 inverted-window class).
    _shared_ctx = _build_kill_context(shot, progress)
    if not isinstance(_shared_ctx, dict):
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: chunk shared kill "
            "context missing; filming not started (fix210)")
    # fix209: chunk bounds continuity + shared-context identity
    # asserted before filming any chunk (attempt4 class).
    # fix210: check errors are NOT swallowed; any exception
    # here stops filming before chunk 1.
    from .stabilize209 import chunk_context_problems as _ccp209
    _ev209 = next((e for e in (shot.get("events") or [])
                   if isinstance(e, dict)
                   and e.get("killer")), {})
    _ctx209 = {
        "killer": _ev209.get("killer"),
        "victim": _ev209.get("victim"),
        "kill_time": _ev209.get("time"),
        "ctx_id": id(_shared_ctx)}
    _chunk_problems209 = _ccp209(bounds, [_ctx209] * n)
    progress(
        f"  [CHUNK-CHECK] {shot.get('shot_id')} chunks={n} "
        f"problems={_chunk_problems209}")
    if _chunk_problems209:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: chunk context invalid "
            f"{_chunk_problems209} (fix210)")
    for i in range(n):
        cshot = _copy.deepcopy(shot)
        cshot["start"] = bounds[i]
        cshot["end"] = bounds[i + 1]
        if _shared_ctx is not None:
            cshot["_kill_context_cache"] = {
                "start": bounds[i], "end": bounds[i + 1],
                "ctx": _shared_ctx}
        # Camera keyframe t is shot-relative; shift by the
        # chunk offset so absolute key times (and thus the
        # AI camera motion) are identical to single-shot
        # filming across chunk boundaries.
        _off = bounds[i] - start
        _cam = cshot.get("camera")
        if isinstance(_cam, dict) and isinstance(
                _cam.get("scene_keyframes"), list):
            for _k in _cam["scene_keyframes"]:
                if isinstance(_k, dict) and isinstance(
                        _k.get("t"), (int, float)):
                    _k["t"] = float(_k["t"]) - _off
        cpath = out.with_name(
            f"{out.stem}_chunk{i}{out.suffix}")
        chunk_paths.append(
            _film_shot_once(cshot, cpath, progress,
                            timeout))
        if isinstance(cshot.get("game_audio"), dict):
            diags.append(cshot["game_audio"])
    # fix210: chunk concat is stream-copy (no normalization),
    # so ALL probe mismatches stop before concat runs.
    from .stabilize209 import probe_mismatch_problems as _pmp
    _infos = [_probe_chunk_info(c) for c in chunk_paths]
    _problems = _pmp(_infos)
    progress(
        f"  [SAR-CHECK] chunk inputs={len(_infos)} "
        f"mismatches={len(_problems)} {_problems[:6]}")
    if _problems:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: chunk concat pre-assert "
            f"failed {_problems} (fix210; concat not run)")
    ffmpeg = _sh.which("ffmpeg") or "ffmpeg"
    list_path = out.with_name(out.stem + "_chunks.txt")
    list_path.write_text(
        "".join(f"file '{Path(c).as_posix()}'\n"
                for c in chunk_paths), encoding="utf-8")
    if out.exists():
        try:
            out.unlink()
        except PermissionError:
            out = out.with_name(
                out.stem + f"_r{int(time.time())}"
                + out.suffix)
    r = _sp.run(
        [ffmpeg, "-y", "-hide_banner", "-nostats",
         "-f", "concat", "-safe", "0", "-i", str(list_path),
         "-c", "copy", str(out)],
        capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not out.exists() \
            or out.stat().st_size < 10000:
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: chunk concat failed "
            f"{(r.stderr or '')[-300:]}")
    # Joined game audio as segment source for the mix.
    seg_wav = out.with_name(out.stem + "_game_seg.wav")
    r = _sp.run(
        [ffmpeg, "-y", "-hide_banner", "-nostats",
         "-i", str(out), "-map", "0:a:0",
         "-c:a", "pcm_s16le", "-ar", "48000", str(seg_wav)],
        capture_output=True, text=True, timeout=300)
    diag = dict(diags[0]) if diags else {}
    diag.update(
        chunked=n,
        missing_reasons=[d.get("missing_reason")
                         for d in diags],
        anchor_http_rtt_mean_ms=[
            d.get("anchor_http_rtt_mean_ms")
            for d in diags],
        anchor_missing=any(d.get("anchor_missing")
                           for d in diags) or None,
        audio_sync_offset_ms=[
            d.get("audio_sync_offset_ms") for d in diags],
        segment_source=(str(seg_wav)
                        if r.returncode == 0
                        and seg_wav.exists() else None),
        source=None)
    if not diag["anchor_missing"]:
        diag.pop("anchor_missing", None)
    shot["game_audio"] = diag
    progress(
        f"  [FILM-CHUNK] {shot.get('shot_id')} joined "
        f"{n} chunks -> {out.name} "
        f"({out.stat().st_size} bytes) "
        f"anchor_missing={diag.get('anchor_missing')}")
    return out



def _capture_game_audio_1x(shot, out, start, end, offset_s,
                           progress):
    """fix177: separate 1x-speed game-audio pass.

    Filming wall time is 3-4.5x game time (lossless recording
    renders slower than realtime) but the captured audio is
    at NORMAL pitch/tempo, just spaced out.  fix163 wrongly
    asetrate-compressed it, raising pitch+tempo (Aimin ear
    verdict montage_42: voices/SFX high and fast).  Instead,
    after filming, seek back and play the segment once at
    1.0x without recording, capturing LoL process-loopback
    audio as-is; anchors map wall clock to game time for an
    exact trim.  No tempo/pitch processing at all.
    Returns (seg_path_or_None, rms, diag_updates)."""
    diag = {"capture_1x": True, "pitch_preserved": True}
    try:
        from . import game_audio as _ga
    except Exception as exc:
        diag.update(mode="bgm_only",
                    capture_error=f"import:{exc}")
        return None, 0.0, diag
    pid = _ga.find_lol_game_pid()
    diag["pid"] = pid
    if not pid or not _ga.capture_available():
        diag.update(mode="bgm_only", anchor_missing=True,
                    missing_reason="capture_unavailable")
        progress(f"  [GAME_AUDIO] 1x pass unavailable pid={pid} "
                 "mode=bgm_only WARNING")
        return None, 0.0, diag
    dur = max(0.1, end - start)
    t0 = start + offset_s
    t1 = end + offset_s
    # Seek paused to segment start.  fix184: montage_43
    # shots 2-3 anchor-missing because 0.4s was not enough
    # for the seek to land (seeking flag still set, anchors
    # jumped).  Wait out seeking like trajectory sampling.
    for _try in range(3):
        _http("POST", "/replay/playback",
              {"time": t0, "paused": True, "speed": 1.0},
              timeout=5.0)
        _seek_deadline = time.monotonic() + 6.0
        cur = None
        while time.monotonic() < _seek_deadline:
            try:
                pb = _http("GET", "/replay/playback",
                           timeout=2.0)
            except Exception:
                time.sleep(0.1)
                continue
            if isinstance(pb, dict):
                cur = pb.get("time")
                if not pb.get("seeking"):
                    break
            time.sleep(0.05)
        if isinstance(cur, (int, float)) and abs(cur - t0) < 0.75:
            break
        progress(f"  [GAME_AUDIO] 1x seek retry "
                 f"shot={shot.get('shot_id')} cur={cur} "
                 f"target={t0:.3f}")
    wav = out.with_name(out.stem + "_game.wav")
    cap = _ga.ProcessLoopbackCapture(pid, wav, progress=progress)
    if not cap.start():
        diag.update(mode="bgm_only", anchor_missing=True,
                    missing_reason="capture_failed",
                    capture_error=cap.error)
        progress(f"  [GAME_AUDIO] 1x capture failed "
                 f"error={cap.error} mode=bgm_only WARNING")
        return None, 0.0, diag
    anchors = []
    _rtts = []
    _http("POST", "/replay/playback",
          {"paused": False, "speed": 1.0}, timeout=5.0)
    deadline = time.monotonic() + dur + 15.0
    last_t = None
    while time.monotonic() < deadline:
        # fix211: anchor wall time is the HTTP request/
        # response midpoint, not the response-return time.
        # The returned game time was sampled somewhere
        # inside the round trip; stamping it at return
        # biased every anchor late by up to the RTT and
        # shifted the whole bed early by that amount.
        # Midpoint halves the worst-case bias; RTT stats
        # are logged so the residual can be settled from
        # the log (no invented compensation constant).
        _t_req = time.monotonic()
        try:
            pb = _http("GET", "/replay/playback", timeout=1.0)
            cur = pb.get("time") if isinstance(pb, dict) else None
        except Exception:
            cur = None
        _t_resp = time.monotonic()
        if isinstance(cur, (int, float)):
            _rtts.append(_t_resp - _t_req)
            anchors.append(((_t_req + _t_resp) / 2.0,
                            float(cur)))
            last_t = float(cur)
            if cur >= t1 - 0.02:
                break
        time.sleep(0.05)
    try:
        _http("POST", "/replay/playback", {"paused": True},
              timeout=5.0)
    except Exception:
        pass
    cdiag = cap.stop()
    diag.update(
        mode="process_loopback", source=str(wav),
        capture_bytes=cdiag.get("bytes"),
        capture_rms=cdiag.get("rms"),
        capture_error=cdiag.get("error"),
        session_volume_original=cdiag.get(
            "session_volume_original"),
        session_volume_raised=cdiag.get(
            "session_volume_raised"),
        session_volume_restored=cdiag.get(
            "session_volume_restored"),
        anchors_n=len(anchors),
        anchor_wall_basis="http_midpoint",
        anchor_http_rtt_mean_ms=(
            round(sum(_rtts) / len(_rtts) * 1000, 1)
            if _rtts else None),
        anchor_http_rtt_max_ms=(
            round(max(_rtts) * 1000, 1) if _rtts else None),
        capture_stream_latency_ms=cdiag.get(
            "stream_latency_ms"),
        capture_first_packet_offset_ms=cdiag.get(
            "first_packet_offset_ms"),
        capture_qpc_used=cdiag.get("qpc_used"),
        capture_qpc_fallback=cdiag.get("qpc_fallback"),
        playback_end_time=last_t)
    wall0, ext0 = _wall_at_game_time_recover(anchors, t0)
    wall1, ext1 = _wall_at_game_time_recover(anchors, t1)
    if ext0 or ext1:
        diag["anchor_extrapolated_start_s"] = ext0
        diag["anchor_extrapolated_end_s"] = ext1
    if wall0 is None and anchors and cap.started_wall:
        # fix184 fallback: first anchor at/after t0 within
        # 1s of game time, back off by the game-time delta
        # (1x pass, so wall delta == game delta).
        for _w, _g in anchors:
            if _g >= t0 and _g - t0 <= 1.0:
                wall0 = _w - (_g - t0)
                diag["anchor_fallback"] = round(_g - t0, 3)
                break
    if wall0 is None or not cap.started_wall:
        diag.update(mode="bgm_only", anchor_missing=True,
                    missing_reason="anchor_missing",
                    anchors_first=anchors[0][1] if anchors else None,
                    anchors_last=anchors[-1][1] if anchors else None)
        progress("  [GAME_AUDIO] 1x anchor missing "
                 f"shot={shot.get('shot_id')} mode=bgm_only "
                 f"anchors={diag['anchors_first']}.."
                 f"{diag['anchors_last']} target={t0:.3f}")
        return None, 0.0, diag
    trim_start = max(0.0, wall0 - cap.started_wall)
    if wall1 is not None:
        diag["wall_ratio"] = round((wall1 - wall0) / dur, 3)
        diag["wall_minus_game_ms"] = round(
            abs((wall1 - wall0) - dur) * 1000, 1)
        diag["audio_sync_offset_ms"] = round(
            ((wall1 - wall0) - dur) * 1000, 1)
    diag["trim_start_s"] = round(trim_start, 3)
    # fix216: capture src 0 == match t0 (start+offset);
    # dedup must normalise on this origin, not shot.start.
    diag["capture_origin_match_s"] = round(t0, 3)
    diag["record_offset_s"] = round(offset_s, 3)
    seg = out.with_name(out.stem + "_game_seg.wav")
    ok, rms = _ga.trim_wav_segment(str(wav), seg, trim_start, dur)
    if not ok:
        diag.update(mode="bgm_only",
                    missing_reason="trim_failed")
        return None, rms, diag
    progress(f"  [GAME_AUDIO] 1x pass done "
             f"shot={shot.get('shot_id')} dur={dur:.2f}s "
             f"wall_ratio={diag.get('wall_ratio')} "
             f"sync_offset_ms={diag.get('audio_sync_offset_ms')} "
             f"anchor_basis=http_midpoint "
             f"http_rtt_mean_ms="
             f"{diag.get('anchor_http_rtt_mean_ms')} "
             f"http_rtt_max_ms="
             f"{diag.get('anchor_http_rtt_max_ms')} "
             f"stream_latency_ms="
             f"{diag.get('capture_stream_latency_ms')} "
             f"first_packet_offset_ms="
             f"{diag.get('capture_first_packet_offset_ms')} "
             f"qpc_used={diag.get('capture_qpc_used')} "
             f"qpc_fallback={diag.get('capture_qpc_fallback')} "
             f"trim_start_s={diag.get('trim_start_s')} "
             f"rms={rms:.1f}")
    return seg, rms, diag


def _record_sequence(shot, out, seq, start, end, timeout, progress):
    # fix121: fixed order with timestamps so the sequence is
    # fully applied before recording starts:
    # detach follow camera -> verify cameraMode -> POST sequence
    # -> settle -> verify cameraMode -> playback -> recording.
    # The old easing GET between POST and settle is deleted:
    # it made the interval variable and easing was never sent
    # (blend=linear only; do not invent a schema).
    _t0 = time.monotonic()
    def _stamp(label):
        progress(f"  [CAM_SEND] {shot.get('shot_id')} {label} "
                 f"t={time.monotonic() - _t0:.3f}s")
    try:
        _http("POST", "/replay/render",
              {"selectionName": "", "cameraAttached": False,
               "cameraMode": "fps"}, timeout=3.0)
    except Exception as exc:
        progress(f"  [CAM_SEND] {shot.get('shot_id')} "
                 f"detach_failed={exc}")
    _stamp("detach")
    try:
        _render_state = _http("GET", "/replay/render", timeout=2.0)
        _mode = (_render_state.get("cameraMode")
                 if isinstance(_render_state, dict) else None)
    except Exception as exc:
        _mode = f"error:{exc}"
    progress(f"  [CAM_SEND] {shot.get('shot_id')} "
             f"cameraMode_before={_mode}")
    # fix124: POST response logged (blend spelling verdict);
    # a rejected experiment blend retries once as linear.
    _post_sequence(seq, shot, progress)
    _stamp("sequence_posted")
    progress(f"  [SEQUENCE] {shot.get('shot_id')} "
             "easing=not_sent settle=0.4s")
    time.sleep(0.4)
    _stamp("settled")
    try:
        _render_state = _http("GET", "/replay/render", timeout=2.0)
        _mode = (_render_state.get("cameraMode")
                 if isinstance(_render_state, dict) else None)
    except Exception as exc:
        _mode = f"error:{exc}"
    progress(f"  [CAM_SEND] {shot.get('shot_id')} "
             f"cameraMode_after_settle={_mode}")
    # fix177: no audio capture during filming (wall time is
    # 3-4.5x game time; that audio must never be tempo/pitch
    # compressed).  A separate 1x pass after filming captures
    # LoL-only audio as-is; see _capture_game_audio_1x.
    _ga_cap = None
    _ga_diag = {"mode": "bgm_only", "pid": None,
                "audio_sync_offset_ms": None,
                "wall_minus_game_ms": None, "source": None}
    _anchors = []
    _anchor_stop = None
    shot["game_audio"] = _ga_diag
    _http("POST", "/replay/playback", {"paused": False, "speed": 1.0}, timeout=5.0)
    _stamp("playback_started")
    _offset_s, _offset_src = _effective_record_offset_s(shot)
    if _offset_s:
        progress(f"  [RECORD-OFFSET] {shot.get('shot_id')} "
                 f"offset_ms={_offset_s * 1000:.1f} "
                 f"source={_offset_src} "
                 f"window={start + _offset_s:.3f}.."
                 f"{end + _offset_s:.3f}")
    req = build_recording_request(str(out), start + _offset_s,
                                  end + _offset_s)
    try:
        _http("POST", "/replay/recording", req, timeout=5.0)
    except Exception:
        try:
            req = dict(req, lossless=False)
            _http("POST", "/replay/recording", req, timeout=5.0)
        except Exception:
            req = dict(req, codec="h264")
            _http("POST", "/replay/recording", req, timeout=5.0)
    _stamp("recording_posted")
    progress(f"  [FILM] {shot.get('shot_id')} {start:.1f}..{end:.1f}s 撮影中...")
    # fix150 diagnostics: per-phase elapsed + disk free, so a
    # timeout log shows which phase consumed the budget.
    try:
        import shutil as _sh
        _free_gb = _sh.disk_usage(str(out.parent)).free / 1e9
    except Exception:
        _free_gb = -1.0
    progress(
        f"  [FILM-PHASE] {shot.get('shot_id')} "
        f"setup_elapsed={time.monotonic() - _t0:.2f}s "
        f"segment={end - start:.2f}s timeout={timeout:.0f}s "
        f"disk_free_gb={_free_gb:.1f} phase=wait_recording")
    # fix150: progress-extended deadline.  While recording
    # currentTime advances the shot is alive (just slow under
    # parallel-render load), so extend up to a hard cap instead
    # of killing a progressing recording at a fixed timeout.
    _wait_t0 = time.monotonic()
    _hard_cap = _wait_t0 + max(timeout, (end - start) * 16 + 120)
    deadline = _wait_t0 + timeout
    seen, last_size, stable = False, -1, 0
    last_cur, last_progress_at, nudges = None, time.monotonic(), 0
    _last_wait_log = _wait_t0
    _last_cur_seen = None
    # fix155: montage_34 runaway.  A 15s segment finished
    # recording (recording=False past endTime) but playback
    # kept running, currentTime advanced for 361s, and the
    # fix150 progress extension kept pushing the deadline
    # while no file ever appeared (size=-1, game-audio wav
    # growing unbounded).  Progress only counts while the
    # recorder is actually recording inside the segment.
    _end_margin = 2.0
    _recording_done_at = None
    _file_grace_s = min(120.0, max(30.0, (end - start) * 4.0))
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
            _last_cur_seen = cur
            # fix155: extend ONLY while recording inside the
            # segment; playback runaway past endTime is not
            # progress and must never extend the deadline.
            if recording is True and cur <= end + _end_margin:
                deadline = min(_hard_cap, max(
                    deadline, time.monotonic() + 30.0))
        # fix155: recording finished and playback is past the
        # segment: pause playback immediately (stops runaway
        # and unbounded game-audio capture), then only wait a
        # bounded grace for the file to flush.
        if seen and recording is False and cur is not None \
                and cur >= end - 0.5:
            if _recording_done_at is None:
                _recording_done_at = time.monotonic()
                progress(
                    f"  [FILM-DONE] {shot.get('shot_id')} "
                    f"recording=False currentTime={cur:.1f} "
                    f"end={end:.1f} pausing playback, "
                    f"file grace={_file_grace_s:.0f}s")
                try:
                    _http("POST", "/replay/playback",
                          {"paused": True}, timeout=3.0)
                except Exception:
                    pass
            deadline = min(
                deadline, _recording_done_at + _file_grace_s)
        if time.monotonic() - _last_wait_log >= 10.0:
            _last_wait_log = time.monotonic()
            progress(
                f"  [FILM-WAIT] {shot.get('shot_id')} "
                f"elapsed={time.monotonic() - _wait_t0:.0f}s "
                f"recording={recording} currentTime={cur} "
                f"size={out.stat().st_size if out.exists() else -1} "
                f"deadline_in={deadline - time.monotonic():.0f}s "
                f"phase=wait_recording")
        size = out.stat().st_size if out.exists() else -1
        stable = stable + 1 if size > 0 and size == last_size else 0
        last_size = size
        if size > 0 and ((recording is False and seen) or stable >= 4):
            break
        # fix166: montage_40 filmed three >=14s segments
        # twice: recording finished past end but the file
        # never appeared (size=-1), burning the full 56s
        # grace each time (~300s with refilms).  If no file
        # exists at all 12s after recording finished, fail
        # fast so the caller refilms immediately.  A file
        # that exists (flushing) still gets the full grace.
        # fix175: long segments (montage_42 shot-005,
        # 13.7s) need longer before the file appears;
        # 12s fail-fast killed all 3 attempts.  Scale the
        # threshold with segment duration (still below
        # the full grace).
        _failfast_s = max(12.0, min(45.0, (end - start) * 3.0))
        if _recording_done_at is not None and size < 0 \
                and time.monotonic() - _recording_done_at \
                > _failfast_s:
            try: _http("POST", "/replay/recording", {"recording": False}, timeout=2.0)
            except Exception: pass
            if _anchor_stop is not None:
                _anchor_stop.set()
            if _ga_cap is not None:
                _ga_cap.stop()
            progress(
                f"  [FILM-GRACE-FAILFAST] {shot.get('shot_id')} "
                f"recording done but no file after "
                f"{_failfast_s:.0f}s "
                f"(grace was {_file_grace_s:.0f}s); refilming")
            raise ReplayFilmError(
                f"{shot.get('shot_id')}: 撮影終了後"
                f"{_failfast_s:.0f}秒経っても"
                f"ファイルが出現しません（再撮影します）"
                f" start={start:.1f} end={end:.1f}")
        # fix150: recording never reported and currentTime not
        # advancing for 20s = recording did not start; fail
        # fast so the caller can retry instead of burning the
        # full timeout in silence (m33 shot-004 had no log at
        # all during its 90s).
        if not seen and time.monotonic() - _wait_t0 > 20.0 \
                and time.monotonic() - last_progress_at > 20.0:
            try: _http("POST", "/replay/recording", {"recording": False}, timeout=2.0)
            except Exception: pass
            if _anchor_stop is not None:
                _anchor_stop.set()
            if _ga_cap is not None:
                _ga_cap.stop()
            try: out.unlink()
            except Exception: pass
            raise ReplayFilmError(
                f"{shot.get('shot_id')}: 撮影が開始しません"
                f"（recording={recording} currentTime={cur} "
                f"start={start:.1f} end={end:.1f}）")
        # Stuck (paused / currentTime frozen): re-send play a few
        # times, then fail fast with evidence instead of 81s.
        if seen and _recording_done_at is None \
                and recording is not False \
                and time.monotonic() - last_progress_at > 4.0:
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
                if _anchor_stop is not None:
                    _anchor_stop.set()
                if _ga_cap is not None:
                    _ga_cap.stop()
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
        if _anchor_stop is not None:
            _anchor_stop.set()
        if _ga_cap is not None:
            _ga_cap.stop()
        try: out.unlink()
        except Exception: pass
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: 撮影タイムアウト"
            f"（{timeout:.0f}s, elapsed="
            f"{time.monotonic() - _wait_t0:.0f}s "
            f"last_currentTime={_last_cur_seen} "
            f"start={start:.1f} end={end:.1f}）")
    try: _http("POST", "/replay/sequence", {}, timeout=2.0)
    except Exception: pass
    if not out.exists() or out.stat().st_size <= 1000:
        # fix110: a 0/tiny-byte file is a failed recording, not a
        # clip (it used to pass size>0 checks downstream).
        raise ReplayFilmError(
            f"{shot.get('shot_id')}: 撮影ファイルができませんでした"
            f"（{out.stat().st_size if out.exists() else 0} bytes）")
    # fix110: verify the actual filmed file (resolution/fps) so a
    # low-res capture is visible in the log, not guessed later.
    # fix236: one combined ffprobe (was two per shot)
    _probe, _frames = _probe_filmed_file(out)
    progress(f"  [FILM] {shot.get('shot_id')} ok "
             f"({out.stat().st_size} bytes"
             + (f", {_probe}" if _probe else "")
             + (f", frames={_frames[0]} last_pts={_frames[1]}s "
                f"effective_fps={_frames[2]}" if _frames else "")
             + ")")
    if _frames and _frames[2] < 50.0:
        progress(f"  [WARN] [FILM] {shot.get('shot_id')} 実効fps "
                 f"{_frames[2]}（60未満: 重複フレームでカクつきます）")
    # fix177: separate 1x-speed game-audio pass + mux.
    if _anchor_stop is not None:
        _anchor_stop.set()
    try:
        _seg, _rms, _upd = _capture_game_audio_1x(
            shot, out, start, end, _offset_s, progress)
        _ga_diag.update(_upd)
        import math as _math
        _ga_diag["segment_rms"] = round(_rms, 1)
        _ga_diag["segment_rms_dbfs"] = round(
            20 * _math.log10(max(_rms, 0.01) / 32768.0), 1)
        if _seg is not None:
            _ga_diag["segment_source"] = str(_seg)
        if _seg is not None and _rms < 8.0:
            progress(
                "  [GAME_AUDIO] WARNING 1x captured LoL audio "
                f"is silent (rms={_rms:.1f}); mode=bgm_only")
            _ga_diag["mode"] = "bgm_only"
            _ga_diag["silent"] = True
            _ga_diag["missing_reason"] = "silent"
        elif _seg is not None and _mux_game_audio(
                out, _seg, progress):
            progress(
                f"  [GAME_AUDIO] present=true "
                f"mode=process_loopback pid={_ga_diag['pid']} "
                f"audio_sync_offset_ms="
                f"{_ga_diag['audio_sync_offset_ms']} "
                f"wall_ratio={_ga_diag.get('wall_ratio')} "
                f"rms={_rms:.1f} "
                f"rms_dbfs={_ga_diag['segment_rms_dbfs']} "
                f"shot={shot.get('shot_id')}")
        else:
            _ga_diag["mode"] = "bgm_only"
            _ga_diag.setdefault(
                "missing_reason", "capture_or_mux_failed")
            progress(
                "  [GAME_AUDIO] WARNING 1x capture/mux failed, "
                f"missing_reason="
                f"{_ga_diag.get('missing_reason')} "
                "mode=bgm_only")
    except Exception as _exc:
        progress(f"  [GAME_AUDIO] 1x finish failed: {_exc} "
                 "mode=bgm_only WARNING")
        _ga_diag["mode"] = "bgm_only"
        _ga_diag["missing_reason"] = \
            f"capture_exception:{type(_exc).__name__}"
    shot["game_audio"] = _ga_diag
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
