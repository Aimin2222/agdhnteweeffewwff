"""VLM-based video critic loop (fix87/89)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import urllib.request
from pathlib import Path

VLM_ENABLED = os.environ.get(
    "MONTAGE_VLM_CRITIC", "1").strip() not in ("0", "false", "no")
VLM_MODEL = os.environ.get(
    "MONTAGE_VLM_MODEL", "ornith-1.5:9b")
VLM_URL = os.environ.get(
    "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434")
VLM_TIMEOUT = int(os.environ.get("MONTAGE_VLM_TIMEOUT", "120"))

BOOST_BLOOM = 0.08
BOOST_CONTRAST = 0.12
BOOST_SATURATION = 0.15
BOOST_SHAKE = 0.25
BOOST_ZOOM = 0.04


def _encode_image(path):
    return base64.b64encode(
        Path(path).read_bytes()).decode("ascii")


def _extract_frame(video_path, t_seconds, out_path, ffmpeg):
    cmd = [
        str(ffmpeg), "-y", "-hide_banner", "-nostats",
        "-ss", f"{t_seconds:.3f}",
        "-i", str(video_path),
        "-frames:v", "1", "-q:v", "3",
        str(out_path),
    ]
    proc = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        timeout=60)
    if proc.returncode or not Path(out_path).is_file():
        return None
    return out_path


def extract_shot_frames(video_path, shot, tmp_dir, ffmpeg):
    out_start = float(shot.get("output_start", 0.0))
    out_end = float(shot.get("output_end", out_start + 3.0))
    dur = max(0.3, out_end - out_start)
    kill_rel = max(0.1, min(
        dur - 0.1,
        float(shot.get("anchor_time", 0.0))
        - float(shot.get("start", 0.0))))
    kill_t = out_start + kill_rel
    kill_t = max(out_start + 0.15, min(out_end - 0.15, kill_t))
    points = [
        ("start", out_start + 0.05),
        ("kill", kill_t),
        ("end", out_end - 0.15),
    ]
    frames = []
    for label, t in points:
        fp = Path(tmp_dir) / (
            f"{shot.get('shot_id', 'shot')}_{label}.jpg")
        result = _extract_frame(video_path, t, fp, ffmpeg)
        if result:
            frames.append((label, result))
    return frames


def _ask_vlm(prompt, image_paths, model, url, timeout):
    images = [_encode_image(p) for p in image_paths]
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
    }
    req = urllib.request.Request(
        f"{url}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read())
    content = (body.get("message") or {}).get("content", "{}")
    return json.loads(content)


def evaluate_shot(shot, frames, cfg, progress=print):
    if not frames:
        return None
    labels = [f[0] for f in frames]
    paths = [f[1] for f in frames]
    ref_paths = []
    if cfg.get("use_janetto_refs", True):
        try:
            from . import janetto_refs
            cat = janetto_refs.shot_category(shot)
            ref_paths = janetto_refs.load_reference_paths(
                cat, limit=cfg.get("ref_frames_per_shot", 3))
        except Exception as exc:
            progress(f"  [CRITIC] refs load failed: {exc}")
    from .janetto_style import build_critic_prompt
    prompt = build_critic_prompt(shot, labels, n_refs=len(ref_paths))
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
            f"  [CRITIC] VLM failed for {shot['shot_id']}: "
            f"{type(exc).__name__}: {exc}")
        return None


def apply_critic_feedback(shot_plan, evaluations, cfg,
                           progress=print):
    changed = 0
    for shot in shot_plan.get("shots") or []:
        ev = evaluations.get(shot["shot_id"])
        if not ev:
            continue
        if shot.get("ai_tier") == "quiet":
            continue
        adj = ev.get("adjustments") or []
        reason = ev.get("reason", "")
        notes = []
        if "boost_bloom" in adj:
            cur = shot.get("ai_bloom_opacity",
                           cfg.get("bloom_opacity", 0.22))
            new = min(0.40, cur + BOOST_BLOOM)
            if new > cur + 0.005:
                shot["ai_bloom_opacity"] = round(new, 3)
                notes.append(f"bloom {cur:.2f}->{new:.2f}")
        if "increase_contrast" in adj:
            cur = shot.get("ai_contrast",
                           cfg.get("skillshot_contrast", 1.08))
            new = min(1.35, cur + BOOST_CONTRAST)
            if new > cur + 0.01:
                shot["ai_contrast"] = round(new, 3)
                notes.append(f"contrast {cur:.2f}->{new:.2f}")
        if "more_saturation" in adj:
            cur = shot.get("ai_saturation",
                           cfg.get("skillshot_saturation", 1.35))
            new = min(1.80, cur + BOOST_SATURATION)
            if new > cur + 0.01:
                shot["ai_saturation"] = round(new, 3)
                notes.append(f"sat {cur:.2f}->{new:.2f}")
        if "stronger_shake" in adj:
            cur = shot.get("ai_shake", 1.0)
            new = min(2.0, cur + BOOST_SHAKE)
            if new > cur + 0.01:
                shot["ai_shake"] = round(new, 2)
                notes.append(f"shake {cur:.2f}->{new:.2f}")
        if "stronger_zoom" in adj:
            cur = shot.get("ai_punch", cfg.get("punch_normal", 0.10))
            new = min(0.30, cur + BOOST_ZOOM)
            if new > cur + 0.005:
                shot["ai_punch"] = round(new, 3)
                notes.append(f"punch {cur:.2f}->{new:.2f}")
        if notes:
            shot.setdefault("ai_reasons", []).append(
                f"VLM評価: {reason} ({', '.join(notes)})")
            shot["critic_boosted"] = True
            changed += 1
            progress(
                f"  [CRITIC] {shot['shot_id']} boosted: "
                f"{', '.join(notes)} ({reason})")
    return shot_plan, changed


def critic_round(shot_plan, video_path, cfg, tmp_dir,
                  progress=print):
    if not cfg.get("critic_enabled", True):
        progress("  [CRITIC] disabled")
        return shot_plan, 0
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    evaluations = {}
    shots = shot_plan.get("shots") or []
    eval_count = 0
    for shot in shots:
        if shot.get("ai_tier") == "quiet":
            progress(f"  [CRITIC] skip {shot['shot_id']} (quiet)")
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
    url = ollama_url or VLM_URL
    model = model or VLM_MODEL
    try:
        req = urllib.request.Request(f"{url}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read())
        models = [m.get("name", "") for m in tags.get("models", [])]
        has = any(model.split(":")[0] in m for m in models)
        return {"available": has, "url": url,
                "model": model, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}