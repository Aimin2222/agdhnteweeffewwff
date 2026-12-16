"""VLM-based video critic loop (fix87/89)."""
from __future__ import annotations

import base64
import json
import math
import re
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from .model_gate import MODEL_LOCK
except ImportError:  # direct script execution / partial vendoring
    import threading
    MODEL_LOCK = threading.RLock()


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
    "MONTAGE_VLM_MODEL", "").strip() or "qwen3-vl:4b"
VLM_URL = (os.environ.get(
    "MONTAGE_OLLAMA_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:11434")
# Measured on the 8GB GTX 1070 Ti (2026-12-16): qwen3-vl:4b cold load +
# one-frame judgment = ~47s, so 120s was too tight for load spikes and caused
# spurious TimeoutError.  300s covers cold load + hidden thinking.
VLM_TIMEOUT = _env_int("MONTAGE_VLM_TIMEOUT", 300, 1, 3600)
# qwen3-vl spends ~700-2000 tokens in its hidden thinking block even
# with think=false; 3 frames need ~7000 context tokens.  16384 fits the
# 8GB GTX 1070 Ti.  Both are overridable for smaller/larger GPUs.
VLM_NUM_CTX = _env_int("MONTAGE_VLM_NUM_CTX", 16384, 2048, 131072)
VLM_NUM_PREDICT = _env_int(
    "MONTAGE_VLM_NUM_PREDICT", 2400, 256, 32768)
# Sending all 3 frames took ~178s per shot on the 8GB card (5 shots would
# exceed 14 minutes).  One kill frame is enough for the color/vividness
# judgment and keeps the critic practical; override with env if desired.
VLM_MAX_FRAMES = _env_int("MONTAGE_VLM_MAX_FRAMES", 1, 1, 8)


def _is_timeout(exc):
    """True for socket/urllib timeouts (incl. URLError wrapping one)."""
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, TimeoutError):
        return True
    return "timed out" in str(exc).lower() or "timeout" in str(
        reason or "").lower()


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
BOOST_SHAKE = 0.15
BOOST_ZOOM = 0.04

# A 1-5 score of 3 or below means "still reads like gameplay".  Only those
# shots are strengthened; the re-render happens at most once.
LOW_SCORE_THRESHOLD = 3.0
CAP_BLOOM = 0.40
CAP_CONTRAST = 1.35
CAP_SATURATION = 1.80
CAP_SHAKE = 1.50
CAP_ZOOM = 0.30
VALID_ADJUSTMENTS = (
    "boost_bloom", "increase_contrast", "more_saturation",
    "stronger_shake", "stronger_zoom",
)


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


def _vlm_payload(prompt, images, model):
    """Build the qwen3-vl:4b chat request.

    keep_alive=0 unloads the vision model immediately after the answer, so
    the 8GB GPU is free while nothing is being judged.  ``think`` must stay
    false for qwen3-family models, otherwise the whole answer budget can be
    spent thinking and the content comes back empty.
    """
    model_s = str(model or VLM_MODEL)
    # Qwen3 soft switch: /no_think reduces the hidden thinking block that
    # otherwise sometimes consumes the whole answer budget.
    prompt_text = str(prompt)
    if "qwen3" in model_s.lower() \
            and not prompt_text.lstrip().startswith("/no_think"):
        prompt_text = "/no_think\n" + prompt_text
    return {
        "model": model_s,
        "messages": [{
            "role": "user",
            "content": prompt_text,
            "images": list(images or []),
        }],
        "stream": False,
        "format": "json",
        "keep_alive": 0,
        # qwen3-vl still writes a hidden thinking block even with
        # think=false.  3 frames need ~6900 context tokens, and the
        # thinking block can exceed 2000 tokens, so a 8192 window
        # truncated the answer (empty content).  16384 fits on the
        # 8GB GTX 1070 Ti (verified on the real machine).
        "options": {"temperature": 0.2, "num_predict": VLM_NUM_PREDICT,
                    "num_ctx": VLM_NUM_CTX},
        "think": False,
    }


def _json_from_text(text):
    """Return the last balanced JSON object in free/thinking text.

    qwen3-vl sometimes emits the JSON inside its thinking block and leaves
    ``content`` empty.  Recovering that object keeps the critic useful
    instead of silently disabling it.
    """
    if not isinstance(text, str) or "{" not in text:
        return None
    depth = 0
    start = -1
    best = None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    best = text[start:i + 1]
    if not best:
        return None
    try:
        data = json.loads(best)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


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
    payload = _vlm_payload(prompt, images, model)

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

    # Never load qwen3-vl while qwen3:4b is still resident.  One lock
    # covers the complete request; keep_alive=0 covers the unload.
    with MODEL_LOCK:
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
    thinking = (message.get("thinking")
                if isinstance(message, dict) else None)
    if isinstance(content, dict):
        return content
    if not isinstance(content, str) or not content.strip():
        recovered = _json_from_text(thinking)
        if recovered is not None:
            return recovered
        raise ValueError("VLM content is empty/not text")
    try:
        return json.loads(content)
    except (TypeError, ValueError):
        recovered = _json_from_text(content)
        if recovered is None:
            recovered = _json_from_text(thinking)
        if recovered is not None:
            return recovered
        raise


def _normalise_score(value):
    try:
        value = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None
    if 1 <= value <= 5:
        return value
    return None


def _normalise_evaluation(result):
    """Keep only score/adjustment fields the renderer can act on."""
    if not isinstance(result, dict):
        return None
    out = dict(result)
    for key in ("vividness", "color_harmony", "motion_energy"):
        out[key] = _normalise_score(result.get(key))
    adj = result.get("adjustments")
    if not isinstance(adj, (list, tuple)):
        adj = []
    out["adjustments"] = [
        str(a) for a in adj if str(a) in VALID_ADJUSTMENTS]
    out["reason"] = str(result.get("reason", ""))[:200]
    out["missing_vs_ref"] = str(
        result.get("missing_vs_ref", ""))[:200]
    scores = [out[k] for k in
              ("vividness", "color_harmony", "motion_energy")
              if out[k] is not None]
    out["score_average"] = (
        round(sum(scores) / len(scores), 2) if scores else None)
    out["low_score"] = bool(
        scores and min(scores) <= LOW_SCORE_THRESHOLD)
    return out


def _fallback_adjustments(ev):
    """Deterministic low-score emphasis when the VLM gives no usable list.

    This keeps the critic useful even when a small local VLM returns only
    scores.  It only proposes effects that already exist in the renderer.
    """
    out = []
    vivid = ev.get("vividness")
    color = ev.get("color_harmony")
    motion = ev.get("motion_energy")
    if vivid is not None and vivid <= LOW_SCORE_THRESHOLD:
        out += ["boost_bloom", "more_saturation"]
    if color is not None and color <= LOW_SCORE_THRESHOLD:
        out += ["more_saturation", "increase_contrast"]
    if motion is not None and motion <= LOW_SCORE_THRESHOLD:
        out += ["stronger_zoom"]
    seen = set()
    return [a for a in out
            if a in VALID_ADJUSTMENTS and not (a in seen or seen.add(a))]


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
    max_frames = _clamp_int(
        cfg.get("vlm_max_frames", VLM_MAX_FRAMES),
        VLM_MAX_FRAMES, 1, 8)
    if len(pairs) > max_frames:
        priority = {"kill": 0, "end": 1, "start": 2}
        ranked = sorted(
            enumerate(pairs),
            key=lambda it: (priority.get(str(it[1][0]), 9), it[0]))
        keep = sorted(i for i, _ in ranked[:max_frames])
        pairs = [pairs[i] for i in keep]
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
            # 3 shot frames + refs must fit the 16k context.  Keep at
            # most 5 images total so thinking + JSON still fit.
            ref_paths = ref_paths[:max(0, 5 - len(paths))]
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
            raise ValueError(f"VLM result not a dict: {type(result)}")
        return _normalise_evaluation(result)
    except Exception as exc:
        if _is_timeout(exc) and cfg.get(
                "critic_abort_on_timeout", True):
            # fix91: do not burn a second full timeout on the compact
            # retry; the caller aborts the round and keeps the output.
            raise TimeoutError(str(exc) or "timed out") from exc
        progress(
            f"  [CRITIC] VLM failed for "
            f"{shot.get('shot_id', '?')}: "
            f"{type(exc).__name__}: {exc}")
    # One compact retry: qwen3-vl can loop in its hidden thinking block on
    # the long prompt.  A short /no_think prompt usually returns scores.
    try:
        compact = build_critic_prompt(
            shot, labels, n_refs=len(ref_paths), compact=True)
        result = _ask_vlm(
            compact, all_paths,
            cfg.get("vlm_model", VLM_MODEL),
            cfg.get("vlm_url", VLM_URL),
            cfg.get("vlm_timeout", VLM_TIMEOUT))
        ev = _normalise_evaluation(result) if isinstance(
            result, dict) else None
        if ev is not None:
            ev["prompt_mode"] = "compact_retry"
            return ev
        raise ValueError("compact retry returned no evaluation")
    except Exception as exc:
        if _is_timeout(exc) and cfg.get(
                "critic_abort_on_timeout", True):
            raise TimeoutError(str(exc) or "timed out") from exc
        progress(
            f"  [CRITIC] compact retry failed for "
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
        if shot.get("critic_boosted"):
            ev["decision"] = "already_boosted"
            continue
        # Older callers may hand us scores without the normaliser fields.
        if "low_score" not in ev:
            ev.update(_normalise_evaluation(ev) or {})
        if not ev.get("low_score"):
            ev["boosted"] = False
            ev["decision"] = "score_ok"
            progress(
                f"  [CRITIC] {shot['shot_id']} kept "
                f"(scores high enough: avg={ev.get('score_average')})")
            continue
        adj = ev.get("adjustments")
        if not isinstance(adj, (list, tuple)):
            adj = []
        adj = [str(a) for a in adj if str(a) in VALID_ADJUSTMENTS]
        if not adj:
            adj = _fallback_adjustments(ev)
        reason = str(ev.get("reason", ""))[:200]
        notes = []
        if "boost_bloom" in adj:
            cur = _finite(shot.get(
                "ai_bloom_opacity",
                cfg.get("bloom_opacity", 0.26)), 0.26)
            new = min(CAP_BLOOM, cur + BOOST_BLOOM)
            if new > cur + 0.005:
                shot["ai_bloom_opacity"] = round(new, 3)
                notes.append(f"bloom {cur:.2f}->{new:.2f}")
        if "increase_contrast" in adj:
            cur = _finite(shot.get(
                "ai_contrast",
                cfg.get("skillshot_contrast", 1.12)), 1.12)
            new = min(CAP_CONTRAST, cur + BOOST_CONTRAST)
            if new > cur + 0.005:
                shot["ai_contrast"] = round(new, 3)
                notes.append(f"contrast {cur:.2f}->{new:.2f}")
        if "more_saturation" in adj:
            cur = _finite(shot.get(
                "ai_saturation",
                cfg.get("skillshot_saturation", 1.45)), 1.45)
            new = min(CAP_SATURATION, cur + BOOST_SATURATION)
            if new > cur + 0.005:
                shot["ai_saturation"] = round(new, 3)
                notes.append(f"sat {cur:.2f}->{new:.2f}")
        if "stronger_shake" in adj:
            cur = _finite(shot.get("ai_shake", 1.0), 1.0)
            new = min(CAP_SHAKE, cur + BOOST_SHAKE)
            if new > cur + 0.005:
                shot["ai_shake"] = round(new, 2)
                notes.append(f"shake {cur:.2f}->{new:.2f}")
        if "stronger_zoom" in adj:
            cur = _finite(shot.get(
                "ai_punch", cfg.get("punch_normal", 0.10)), 0.10)
            new = min(CAP_ZOOM, cur + BOOST_ZOOM)
            if new > cur + 0.005:
                shot["ai_punch"] = round(new, 3)
                notes.append(f"punch {cur:.2f}->{new:.2f}")
        ev["applied_adjustments"] = list(adj)
        ev["boost_notes"] = list(notes)
        if notes:
            reasons = shot.get("ai_reasons")
            if not isinstance(reasons, list):
                reasons = []
                shot["ai_reasons"] = reasons
            reasons.append(
                f"VLM評価: {reason} ({', '.join(notes)})")
            shot["critic_boosted"] = True
            ev["boosted"] = True
            ev["decision"] = "boosted_low_score"
            changed += 1
            progress(
                f"  [CRITIC] {shot['shot_id']} boosted: "
                f"{', '.join(notes)} ({reason})")
        else:
            ev["boosted"] = False
            ev["decision"] = "no_effect_room"
    return shot_plan, changed


def critic_round(shot_plan, video_path, cfg, tmp_dir,
                  progress=print, diagnostics=None):
    progress = _safe_progress(progress)
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    if not isinstance(cfg, dict):
        cfg = {}
    model = str(cfg.get("vlm_model", VLM_MODEL))
    diag.update({
        "enabled": bool(cfg.get("critic_enabled", True)),
        "model": model,
        "evaluated": 0, "changed": 0, "rerender": False,
        "evaluations": {}, "boosted_shots": [],
        "error": "",
    })
    if not isinstance(shot_plan, dict):
        diag["error"] = "shot_plan is not a dict"
        return shot_plan, 0
    if not cfg.get("critic_enabled", True):
        progress("  [CRITIC] disabled")
        diag["enabled"] = False
        diag["error"] = "disabled"
        return shot_plan, 0
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    evaluations = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    eval_count = 0
    quiet_count = 0
    no_frame_count = 0
    failures = []
    for shot in shots:
        if not isinstance(shot, dict) \
                or not isinstance(shot.get("shot_id"), (str, int)) \
                or isinstance(shot.get("shot_id"), bool):
            # An unhashable shot_id would crash the
            # evaluations dict assignment below.
            continue
        # quiet でも評価をスキップしない: 以前は AI が全ショット quiet を
        # 返したため evaluated=0 になっていた。全ショットを実際に判定する。
        if shot.get("ai_tier") == "quiet":
            quiet_count += 1
        frames = extract_shot_frames(
            video_path, shot, tmp_dir, ffmpeg)
        if not frames:
            no_frame_count += 1
            failures.append(f"{shot['shot_id']}: no_frames")
            progress(
                f"  [CRITIC] no frames for {shot['shot_id']}")
            continue
        progress(f"  [CRITIC] model={model} judging "
                 f"{shot['shot_id']}...")
        _t0 = time.monotonic()
        try:
            ev = evaluate_shot(shot, frames, cfg, progress)
        except TimeoutError:
            # fix91 (Aimin): on timeout, finish generation with the
            # current rendered output as-is. No more shots, no retry,
            # no re-render.
            progress(
                f"  [CRITIC] TIMEOUT at {shot['shot_id']} - "
                "aborting critic round, keeping current output")
            diag["evaluated"] = eval_count
            diag["quiet_shots"] = 0
            diag["quiet_in_plan"] = quiet_count
            diag["no_frame_shots"] = no_frame_count
            diag["failures"] = failures + [
                f"{shot['shot_id']}: timeout"]
            diag["evaluations"] = evaluations
            diag["error"] = "timeout"
            diag["reason"] = f"{shot['shot_id']}: timeout"
            diag["aborted_on_timeout"] = True
            shot_plan["critic"] = diag
            return shot_plan, 0
        _elapsed = time.monotonic() - _t0
        if ev:
            evaluations[shot["shot_id"]] = ev
            eval_count += 1
            progress(
                f"  [CRITIC] {shot['shot_id']}: "
                f"vivid={ev.get('vividness')}, "
                f"color={ev.get('color_harmony')}, "
                f"motion={ev.get('motion_energy')}, "
                f"avg={ev.get('score_average')}, "
                f"low={bool(ev.get('low_score'))}, "
                f"adj={ev.get('adjustments')}, "
                f"elapsed={_elapsed:.1f}s")
        else:
            failures.append(f"{shot['shot_id']}: evaluation_failed")
    diag["evaluated"] = eval_count
    diag["quiet_shots"] = 0
    diag["quiet_in_plan"] = quiet_count
    diag["no_frame_shots"] = no_frame_count
    diag["failures"] = failures
    if not evaluations:
        _fail_txt = ", ".join(failures[:8]) or "unknown"
        progress(
            f"  [CRITIC] no evaluations "
            f"(model={model}, shots={len(shots)}, "
            f"no_frames={no_frame_count}, failures={_fail_txt})")
        diag["error"] = "no_evaluations"
        diag["reason"] = _fail_txt
        shot_plan["critic"] = diag
        return shot_plan, 0
    shot_plan, changed = apply_critic_feedback(
        shot_plan, evaluations, cfg, progress)
    diag["evaluations"] = evaluations
    diag["changed"] = int(changed)
    diag["rerender"] = bool(changed > 0)
    diag["boosted_shots"] = [
        key for key, ev in evaluations.items()
        if isinstance(ev, dict) and ev.get("boosted")]
    progress(
        f"  [CRITIC] {eval_count} evaluated, {changed} boosted, "
        f"re-render={'yes' if changed else 'no'}")
    shot_plan["critic"] = diag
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