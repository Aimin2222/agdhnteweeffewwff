"""VLM-based video critic loop (fix87/89)."""
from __future__ import annotations

import base64
import json
import math
import re
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

def _env_int(name, default, lo, hi):
    try:
        value = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


VLM_ENABLED = os.environ.get(
    "MONTAGE_VLM_CRITIC", "1").strip().lower() not in (
        "0", "false", "no", "off")
VLM_MODEL = os.environ.get(
    "MONTAGE_VLM_MODEL", "").strip() or "ornith-1.5:9b"
VLM_URL = (os.environ.get(
    "MONTAGE_OLLAMA_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:11434")
VLM_TIMEOUT = _env_int("MONTAGE_VLM_TIMEOUT", 120, 1, 3600)


def _finite(value, default):
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if math.isfinite(value) else default


def _safe_progress(progress):
    """Logging must never break production (cp932 console
    UnicodeEncodeError / broken pipe from the default print)."""
    if not callable(progress):
        progress = print
    def emit(message):
        try:
            progress(message)
        except Exception:
            pass
    return emit


def _clamp_int(value, default, lo, hi):
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, value))

BOOST_BLOOM = 0.08
BOOST_CONTRAST = 0.12
BOOST_SATURATION = 0.15
BOOST_SHAKE = 0.25
BOOST_ZOOM = 0.04


def _encode_image(path):
    return base64.b64encode(
        Path(path).read_bytes()).decode("ascii")


def _extract_frame(video_path, t_seconds, out_path, ffmpeg):
    t_seconds = max(0.0, _finite(t_seconds, 0.0))
    cmd = [
        str(ffmpeg), "-y", "-hide_banner", "-nostats",
        "-ss", f"{t_seconds:.3f}",
        "-i", str(video_path),
        "-frames:v", "1", "-q:v", "3",
        str(out_path),
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        # ffmpeg missing (FileNotFoundError) or hung (timeout):
        # no frame, critic simply skips this shot.
        return None
    try:
        if proc.returncode or not Path(out_path).is_file():
            return None
    except OSError:
        return None
    return out_path


def extract_shot_frames(video_path, shot, tmp_dir, ffmpeg):
    if not isinstance(shot, dict):
        shot = {}
    out_start = max(0.0, _finite(shot.get("output_start"), 0.0))
    out_end = _finite(shot.get("output_end"), out_start + 3.0)
    if out_end <= out_start:
        out_end = out_start + 3.0
    dur = max(0.3, out_end - out_start)
    kill_rel = max(0.1, min(
        dur - 0.1,
        _finite(shot.get("anchor_time"), 0.0)
        - _finite(shot.get("start"), 0.0)))
    kill_t = out_start + kill_rel
    kill_t = max(out_start + 0.15, min(out_end - 0.15, kill_t))
    points = [
        ("start", out_start + 0.05),
        ("kill", kill_t),
        ("end", out_end - 0.15),
    ]
    frames = []
    try:
        tmp_dir = Path(tmp_dir)
        # ffmpeg cannot create the output file when the
        # directory does not exist yet; that silently
        # disabled the critic for the whole round.
        tmp_dir.mkdir(parents=True, exist_ok=True)
    except (TypeError, ValueError, OSError):
        return []
    # shot_id goes into a filename: strip path separators and
    # Windows-illegal characters so it cannot escape tmp_dir
    # or make ffmpeg fail on an invalid name.
    safe_id = re.sub(
        r"[^0-9A-Za-z_.-]+", "_",
        str(shot.get("shot_id") or "shot")).strip("._-")[:64] \
        or "shot"
    for label, t in points:
        fp = tmp_dir / f"{safe_id}_{label}.jpg"
        result = _extract_frame(video_path, t, fp, ffmpeg)
        if result:
            frames.append((label, result))
    return frames


def _ask_vlm(prompt, image_paths, model, url, timeout):
    model = str(model or VLM_MODEL)
    url = str(url or VLM_URL).rstrip("/")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError(f"invalid Ollama URL: {url!r}")
    timeout = max(1.0, min(3600.0, _finite(timeout, VLM_TIMEOUT)))
    images = []
    for p in list(image_paths or [])[:8]:
        try:
            if Path(p).stat().st_size > 8_000_000:
                continue  # oversized frame: skip, send the rest
            images.append(_encode_image(p))
        except (OSError, ValueError):
            continue  # vanished frame/ref: send the rest
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": prompt,
            "images": images,
        }],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_predict": 600},
        # Thinking models otherwise spend the whole
        # num_predict budget reasoning and return empty
        # content; retried without it on HTTP 400 below.
        "think": False,
    }

    def _post(body_payload):
        req = urllib.request.Request(
            f"{url}/api/chat",
            data=json.dumps(body_payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("VLM response too large")
        return json.loads(raw)

    try:
        body = _post(payload)
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        payload.pop("think", None)
        body = _post(payload)
    if not isinstance(body, dict):
        raise ValueError(f"ollama body not a dict: {type(body)}")
    message = body.get("message")
    content = (message.get("content", "{}")
               if isinstance(message, dict) else "{}")
    if isinstance(content, dict):
        return content
    if not isinstance(content, str) or not content.strip():
        raise ValueError("VLM content is empty/not text")
    return json.loads(content)


def evaluate_shot(shot, frames, cfg, progress=print):
    progress = _safe_progress(progress)
    if not isinstance(shot, dict):
        shot = {}
    if not isinstance(cfg, dict):
        cfg = {}
    if not isinstance(frames, (list, tuple)) or not frames:
        return None
    pairs = [f for f in frames
             if isinstance(f, (list, tuple)) and len(f) >= 2]
    if not pairs:
        return None
    labels = [str(f[0]) for f in pairs]
    paths = [f[1] for f in pairs]
    ref_paths = []
    if cfg.get("use_janetto_refs", True):
        try:
            from . import janetto_refs
            cat = janetto_refs.shot_category(shot)
            ref_paths = janetto_refs.load_reference_paths(
                cat, limit=_clamp_int(
                    cfg.get("ref_frames_per_shot", 3), 3, 0, 6))
            if not isinstance(ref_paths, list):
                ref_paths = []
        except Exception as exc:
            progress(f"  [CRITIC] refs load failed: {exc}")
    try:
        from .janetto_style import build_critic_prompt
        prompt = build_critic_prompt(
            shot, labels, n_refs=len(ref_paths))
    except Exception as exc:
        progress(f"  [CRITIC] prompt build failed: {exc}")
        return None
    all_paths = paths + ref_paths
    try:
        result = _ask_vlm(
            prompt, all_paths,
            cfg.get("vlm_model", VLM_MODEL),
            cfg.get("vlm_url", VLM_URL),
            cfg.get("vlm_timeout", VLM_TIMEOUT))
        if not isinstance(result, dict):
            return None
        return result
    except Exception as exc:
        progress(
            f"  [CRITIC] VLM failed for "
            f"{shot.get('shot_id', '?')}: "
            f"{type(exc).__name__}: {exc}")
        return None


def apply_critic_feedback(shot_plan, evaluations, cfg,
                           progress=print):
    progress = _safe_progress(progress)
    if not isinstance(cfg, dict):
        cfg = {}
    if not isinstance(evaluations, dict):
        evaluations = {}
    changed = 0
    plan_shots = (shot_plan.get("shots")
                  if isinstance(shot_plan, dict) else None)
    for shot in (plan_shots if isinstance(plan_shots, list)
                 else []):
        if not isinstance(shot, dict) or "shot_id" not in shot:
            continue
        try:
            ev = evaluations.get(shot["shot_id"])
        except TypeError:
            continue
        if not isinstance(ev, dict) or not ev:
            continue
        if shot.get("ai_tier") == "quiet":
            continue
        adj = ev.get("adjustments")
        if not isinstance(adj, (list, tuple)):
            adj = []
        adj = [a for a in adj if isinstance(a, str)]
        reason = str(ev.get("reason", ""))[:200]
        notes = []
        if "boost_bloom" in adj:
            cur = _finite(shot.get(
                "ai_bloom_opacity",
                cfg.get("bloom_opacity", 0.22)), 0.22)
            new = min(0.40, cur + BOOST_BLOOM)
            if new > cur + 0.005:
                shot["ai_bloom_opacity"] = round(new, 3)
                notes.append(f"bloom {cur:.2f}->{new:.2f}")
        if "increase_contrast" in adj:
            cur = _finite(shot.get(
                "ai_contrast",
                cfg.get("skillshot_contrast", 1.08)), 1.08)
            new = min(1.35, cur + BOOST_CONTRAST)
            if new > cur + 0.01:
                shot["ai_contrast"] = round(new, 3)
                notes.append(f"contrast {cur:.2f}->{new:.2f}")
        if "more_saturation" in adj:
            cur = _finite(shot.get(
                "ai_saturation",
                cfg.get("skillshot_saturation", 1.35)), 1.35)
            new = min(1.80, cur + BOOST_SATURATION)
            if new > cur + 0.01:
                shot["ai_saturation"] = round(new, 3)
                notes.append(f"sat {cur:.2f}->{new:.2f}")
        if "stronger_shake" in adj:
            cur = _finite(shot.get("ai_shake", 1.0), 1.0)
            new = min(2.0, cur + BOOST_SHAKE)
            if new > cur + 0.01:
                shot["ai_shake"] = round(new, 2)
                notes.append(f"shake {cur:.2f}->{new:.2f}")
        if "stronger_zoom" in adj:
            cur = _finite(shot.get(
                "ai_punch", cfg.get("punch_normal", 0.10)), 0.10)
            new = min(0.30, cur + BOOST_ZOOM)
            if new > cur + 0.005:
                shot["ai_punch"] = round(new, 3)
                notes.append(f"punch {cur:.2f}->{new:.2f}")
        if notes:
            reasons = shot.get("ai_reasons")
            if not isinstance(reasons, list):
                reasons = []
                shot["ai_reasons"] = reasons
            reasons.append(
                f"VLM評価: {reason} ({', '.join(notes)})")
            shot["critic_boosted"] = True
            changed += 1
            progress(
                f"  [CRITIC] {shot['shot_id']} boosted: "
                f"{', '.join(notes)} ({reason})")
    return shot_plan, changed


def critic_round(shot_plan, video_path, cfg, tmp_dir,
                  progress=print):
    progress = _safe_progress(progress)
    if not isinstance(cfg, dict):
        cfg = {}
    if not isinstance(shot_plan, dict):
        return shot_plan, 0
    if not cfg.get("critic_enabled", True):
        progress("  [CRITIC] disabled")
        return shot_plan, 0
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    evaluations = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    eval_count = 0
    for shot in shots:
        if not isinstance(shot, dict) \
                or not isinstance(shot.get("shot_id"), (str, int)) \
                or isinstance(shot.get("shot_id"), bool):
            # An unhashable shot_id would crash the
            # evaluations dict assignment below.
            continue
        if shot.get("ai_tier") == "quiet":
            progress(
                f"  [CRITIC] skip {shot['shot_id']} (quiet)")
            continue
        frames = extract_shot_frames(
            video_path, shot, tmp_dir, ffmpeg)
        if not frames:
            progress(
                f"  [CRITIC] no frames for {shot['shot_id']}")
            continue
        ev = evaluate_shot(shot, frames, cfg, progress)
        if ev:
            evaluations[shot["shot_id"]] = ev
            eval_count += 1
            progress(
                f"  [CRITIC] {shot['shot_id']}: "
                f"vivid={ev.get('vividness')}, "
                f"color={ev.get('color_harmony')}, "
                f"motion={ev.get('motion_energy')}, "
                f"adj={ev.get('adjustments')}")
    if not evaluations:
        progress("  [CRITIC] no evaluations")
        return shot_plan, 0
    shot_plan, changed = apply_critic_feedback(
        shot_plan, evaluations, cfg, progress)
    progress(
        f"  [CRITIC] {eval_count} evaluated, {changed} boosted")
    return shot_plan, changed


def status(ollama_url=None, model=None):
    if not VLM_ENABLED:
        return {"available": False, "reason": "disabled"}
    url = str(ollama_url or VLM_URL).rstrip("/")
    model = str(model or VLM_MODEL)
    try:
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError(f"invalid Ollama URL: {url!r}")
        req = urllib.request.Request(f"{url}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read(1_000_001))
        raw_models = (tags.get("models")
                      if isinstance(tags, dict) else None)
        models = [m["name"] for m in
                  (raw_models if isinstance(raw_models, list)
                   else [])
                  if isinstance(m, dict)
                  and isinstance(m.get("name"), str)]
        base = model.split(":")[0]
        has = any(m == model or m.startswith(base + ":")
                  for m in models)
        return {"available": has, "url": url,
                "model": model, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}