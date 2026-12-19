"""VLM-based video critic loop (fix87/89)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

VLM_ENABLED = os.environ.get(
    "MONTAGE_VLM_CRITIC", "1").strip() not in ("0", "false", "no")
VLM_MODEL = os.environ.get(
    "MONTAGE_VLM_MODEL", "qwen3-vl-janetto-v3:latest")
VLM_URL = os.environ.get(
    "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434")
VLM_TIMEOUT = int(os.environ.get("MONTAGE_VLM_TIMEOUT", "120"))
VLM_MAX_SIDE = 448

BOOST_BLOOM = 0.08
BOOST_CONTRAST = 0.12
BOOST_SATURATION = 0.15
BOOST_SHAKE = 0.25
BOOST_ZOOM = 0.04


def _encode_image(path):
    return base64.b64encode(
        Path(path).read_bytes()).decode("ascii")


def _dimensions_from_bytes(data):
    """Read (width, height) from a JPEG or PNG header without new deps."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return (int.from_bytes(data[16:20], "big"),
                int.from_bytes(data[20:24], "big"))
    if data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xFF:
            i += 1
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if seg_len < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                      0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height)
        i += 2 + seg_len
    return None


def _image_dimensions(path):
    try:
        return _dimensions_from_bytes(Path(path).read_bytes())
    except Exception:
        return None


def _scale_for_vlm(src, dst, ffmpeg, max_side=VLM_MAX_SIDE):
    """Scale one image so its long edge is <= max_side (ffmpeg only).

    Returns the verified (width, height) of the written JPEG, or None when
    scaling failed or the result still exceeds max_side.
    """
    try:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(ffmpeg), "-y", "-hide_banner", "-nostats",
            "-i", str(src),
            "-frames:v", "1",
            "-vf",
            f"scale='min({max_side},iw)':'min({max_side},ih)'"
            ":force_original_aspect_ratio=decrease",
            "-q:v", "3",
            str(dst),
        ]
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=60)
        if proc.returncode or not Path(dst).is_file():
            return None
        dims = _image_dimensions(dst)
        if not dims:
            return None
        w, h = dims
        if w <= 0 or h <= 0 or max(w, h) > max_side:
            return None
        return (w, h)
    except Exception:
        return None


def _extract_frame(video_path, t_seconds, out_path, ffmpeg):
    cmd = [
        str(ffmpeg), "-y", "-hide_banner", "-nostats",
        "-ss", f"{t_seconds:.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf",
        f"scale='min({VLM_MAX_SIDE},iw)':'min({VLM_MAX_SIDE},ih)'"
        ":force_original_aspect_ratio=decrease",
        "-q:v", "3",
        str(out_path),
    ]
    proc = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        timeout=60)
    if proc.returncode or not Path(out_path).is_file():
        return None
    dims = _image_dimensions(out_path)
    if not dims or max(dims) > VLM_MAX_SIDE:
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


def _vlm_payload(prompt, images, model):
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": "/no_think\n" + str(prompt),
                "images": images,
            },
            # qwen3-vl ignores think:false alone; prefill an empty think block.
            {
                "role": "assistant",
                "content": "<think>\n\n</think>\n\n",
            },
        ],
        "think": False,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_predict": 600},
    }


def _post_vlm(payload, url, timeout):
    req = urllib.request.Request(
        f"{url}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read())
    content = (body.get("message") or {}).get("content", "{}")
    return json.loads(content)


def _ask_vlm(prompt, image_paths, model, url, timeout):
    images = [_encode_image(p) for p in image_paths]
    payload = _vlm_payload(prompt, images, model)
    try:
        return _post_vlm(payload, url, timeout)
    except urllib.error.HTTPError as e:
        if e.code == 400 and "think" in payload:
            payload.pop("think", None)
            return _post_vlm(payload, url, timeout)
        raise


def _unload_vlm(cfg, progress=print):
    """Unload the critic model after a round (also on failure)."""
    url = str(cfg.get("vlm_url", VLM_URL)).rstrip("/")
    model = cfg.get("vlm_model", VLM_MODEL)
    try:
        req = urllib.request.Request(
            f"{url}/api/generate",
            data=json.dumps({
                "model": model, "keep_alive": 0,
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except Exception as exc:
        progress(
            f"  [CRITIC] unload request failed for {model}: "
            f"{type(exc).__name__}: {exc}")
        return
    try:
        req = urllib.request.Request(f"{url}/api/ps")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read())
        names = [m.get("name") or m.get("model") or ""
                 for m in (body.get("models") or [])
                 if isinstance(m, dict)]
        base = str(model).split(":")[0]
        still = [n for n in names if n and (
            n == model or n.split(":")[0] == base)]
        if still:
            progress(
                f"  [CRITIC] unload requested for {model}, "
                f"still loaded in /api/ps: {still}")
        elif names:
            progress(
                f"  [CRITIC] unloaded {model} "
                f"(/api/ps: {names})")
        else:
            progress(
                f"  [CRITIC] unloaded {model} "
                f"(/api/ps empty)")
    except Exception as exc:
        progress(
            f"  [CRITIC] unloaded {model}; "
            f"/api/ps check failed: {type(exc).__name__}: {exc}")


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
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    try:
        with tempfile.TemporaryDirectory(prefix="critic-img-") as td:
            td = Path(td)
            scaled_shots = []
            for i, p in enumerate(paths):
                dst = td / f"shot_{i:02d}.jpg"
                dims = _scale_for_vlm(p, dst, ffmpeg)
                if not dims:
                    progress(
                        f"  [CRITIC] image prepare failed: {p}")
                    return None
                scaled_shots.append(dst)
            scaled_refs = []
            for i, p in enumerate(ref_paths):
                dst = td / f"ref_{i:02d}.jpg"
                dims = _scale_for_vlm(p, dst, ffmpeg)
                if not dims:
                    progress(
                        f"  [CRITIC] ref image skipped (scale failed): {p}")
                    continue
                scaled_refs.append(dst)
            all_paths = scaled_shots + scaled_refs
            sizes = [_image_dimensions(p) for p in all_paths]
            max_side = max((max(w, h) for w, h in sizes if w and h),
                           default=0)
            progress(
                f"  [CRITIC] {shot['shot_id']}: {len(all_paths)} images "
                f"<= {VLM_MAX_SIDE}px (max={max_side}, "
                f"sizes={['%dx%d' % s for s in sizes if s]})")
            prompt = build_critic_prompt(
                shot, labels, n_refs=len(scaled_refs))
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
    model = cfg.get("vlm_model", VLM_MODEL)
    if not cfg.get("critic_enabled", True):
        progress("  [CRITIC] disabled")
        shot_plan["critic"] = {
            "enabled": False, "model": model,
            "status": "DISABLED", "evaluated": 0, "changed": 0,
            "error": "disabled",
        }
        return shot_plan, 0
    info = {
        "enabled": True, "model": model, "status": "RUNNING",
        "evaluated": 0, "changed": 0, "attempted": 0,
        "error": "", "reasons": [],
    }
    shot_plan["critic"] = info
    progress(f"  [CRITIC] model={model}")
    try:
        ffmpeg = cfg.get("ffmpeg", "ffmpeg")
        evaluations = {}
        shots = shot_plan.get("shots") or []
        eval_count = 0
        attempted = 0
        for shot in shots:
            if shot.get("ai_tier") == "quiet":
                progress(f"  [CRITIC] skip {shot['shot_id']} (quiet)")
                continue
            attempted += 1
            frames = extract_shot_frames(
                video_path, shot, tmp_dir, ffmpeg)
            if not frames:
                progress(
                    f"  [CRITIC] no frames for {shot['shot_id']}")
                info["reasons"].append(
                    f"{shot.get('shot_id')}: no_frames")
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
            else:
                info["reasons"].append(
                    f"{shot.get('shot_id')}: no_evaluation")
        info["attempted"] = attempted
        info["evaluated"] = eval_count
        if not evaluations:
            if attempted == 0:
                info["status"] = "SKIPPED"
                progress(
                    "  [CRITIC] no evaluable shots (all quiet/no shots)")
                return shot_plan, 0
            info["status"] = "UNAVAILABLE"
            info["error"] = (
                "critic could not evaluate any shot "
                f"({model}): " + "; ".join(info["reasons"]))
            progress(f"  [CRITIC] no evaluations (critic未実施: {model})")
            raise RuntimeError(info["error"])
        shot_plan, changed = apply_critic_feedback(
            shot_plan, evaluations, cfg, progress)
        info["status"] = "USED"
        info["changed"] = changed
        progress(
            f"  [CRITIC] {eval_count} evaluated, {changed} boosted")
        return shot_plan, changed
    except Exception as exc:
        if not info.get("error"):
            info["status"] = "UNAVAILABLE"
            info["error"] = f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        if cfg.get("critic_enabled", True):
            _unload_vlm(cfg, progress)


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
