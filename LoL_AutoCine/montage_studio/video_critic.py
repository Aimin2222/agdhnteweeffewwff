"""VLM video-critic loop (fix88, DeepSeek stage 3).

The numeric AI (qwen3:4b) never sees the picture, so "too
plain" is undetectable to it.  After a bundle renders, this
module extracts start / kill / end frames per shot from the
assembled MP4 and asks a local vision model (ornith-1.5:9b,
already installed, vision-capable) to rate vividness / colour
harmony / motion energy against the janetto criteria below,
then boosts the presentation parameters of weak shots within
the existing renderer caps.  The caller re-renders once;
unchanged segments are reused from cache.

Boundaries (unchanged from fix79-87): the VLM only picks from
a fixed adjustment vocabulary, every boost is clamped to the
same caps validate_presentation enforces, kill text and film
grain stay abolished, slow-motion breakpoints (duration) are
never touched, and any failure returns "no change" so the
finished montage is never lost.  No download: if the vision
model is not installed the loop is skipped.
"""
from __future__ import annotations

import base64
import copy
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

from .planner import FPS

# janetto few-shot criteria (measured style, fix86 definition
# expanded with concrete good/weak examples).  Caps named here
# mirror the real renderer caps; DeepSeek's looser numbers
# (shake 2.0, punch 0.30, saturation 1.8, SKILLSHOT text)
# are NOT adopted -- text is abolished and the caps exist to
# prevent flicker/mosaic.
JANETTO_CRITERIA = (
    "Janetto-style criteria (measured from 830 clips):\n"
    "1. VIVIDNESS 1-5: 5 = skill/skin effects visibly glow at "
    "the peak, kill moment layers flash + chromatic aberration "
    "+ zoom punch + colour shift together; 3 = one effect at "
    "a time; 1 = flat, looks like raw gameplay.\n"
    "2. COLOR_HARMONY 1-5: 5 = wide shot restrained, colour "
    "shifts only at the peak (warm finale, sun skill peak, "
    "greencut build-up), warm fog colour; 1 = washed out or "
    "accidental.\n"
    "3. MOTION_ENERGY 1-5: 5 = wide positioning read, slow "
    "orbit about 2 deg/s, push-in only at the kill, pitch "
    "falling toward the subject, cut and accent land on the "
    "beat/downbeat; 1 = static, jerky, or off-beat.\n"
    "GOOD example (vividness 5): skill kill, sun colour peak, "
    "effects glowing, deep slow at the kill, camera pushing "
    "in slowly, accent on the downbeat.\n"
    "WEAK example (vividness 2): kill visible but no flash, "
    "no colour accent, camera static, no slow, accent "
    "between beats. Looks like a replay capture.\n"
    "Adjustment vocabulary (choose only from these): "
    "boost_bloom, increase_contrast, more_saturation, "
    "stronger_shake, stronger_zoom, stronger_flash. "
    "Never suggest text overlays or film grain.\n")

ADJUSTMENTS = ("boost_bloom", "increase_contrast",
               "more_saturation", "stronger_shake",
               "stronger_zoom", "stronger_flash")
SCORE_KEYS = ("vividness", "color_harmony", "motion_energy")
# A shot is boosted only when the VLM both scores it weak and
# names an adjustment; quiet shots are restrained on purpose.
WEAK_SCORE = 3


def critic_config(project=None):
    """Env/project config; never downloads anything."""
    raw = {}
    if isinstance(project, dict) and isinstance(
            project.get("video_critic"), dict):
        raw = project["video_critic"]
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        enabled = None
    env = os.environ.get("MONTAGE_VLM_CRITIC", "").strip().casefold()
    if env in ("0", "false", "no", "off"):
        enabled = False
    elif env in ("1", "true", "yes", "on"):
        enabled = True
    model = (os.environ.get("MONTAGE_VLM_MODEL", "").strip()
             or raw.get("model") or "ornith-1.5:9b")
    return {"enabled": enabled, "model": str(model)}


def build_critic_prompt(shot, row, frame_labels):
    tier = (row or {}).get("tier", "medium")
    return (
        "You are a League of Legends montage editor evaluating "
        f"frames from one shot (labels: {frame_labels}).\n"
        f"Shot context: tier={tier}, "
        f"finale={bool((row or {}).get('is_final'))}, "
        f"multi_kill={bool((row or {}).get('multi_kill'))}, "
        f"music_energy={(row or {}).get('energy')}.\n"
        + JANETTO_CRITERIA
        + "Rate each dimension 1-5, list adjustments, explain "
        "briefly in Japanese. Respond with ONLY a JSON object: "
        '{"vividness": 1-5, "color_harmony": 1-5, '
        '"motion_energy": 1-5, "adjustments": ["boost_bloom"], '
        '"reason": "日本語で理由"}')


def validate_evaluation(value):
    """Strict VLM answer validation; None on anything off."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in SCORE_KEYS:
        score = value.get(key)
        if isinstance(score, bool) \
                or not isinstance(score, (int, float)) \
                or not math.isfinite(float(score)) \
                or not 1 <= float(score) <= 5:
            return None
        out[key] = round(float(score), 2)
    adjustments = value.get("adjustments")
    if not isinstance(adjustments, list) or len(adjustments) > 6 \
            or any(a not in ADJUSTMENTS for a in adjustments):
        return None
    out["adjustments"] = list(dict.fromkeys(adjustments))
    reason = value.get("reason", "")
    out["reason"] = str(reason)[:240] if isinstance(
        reason, str) else ""
    return out


def shot_frame_times(shot):
    """(label, seconds) start / kill / end inside the output."""
    start = int(shot["output_start"]) / FPS
    end = int(shot["output_end"]) / FPS
    anchor = shot.get("anchor_output")
    kill = (int(anchor) / FPS if isinstance(anchor, int)
            else (start + end) / 2)
    kill = max(start + 0.1, min(end - 0.1, kill))
    return [("start", start + 0.05), ("kill", kill),
            ("end", max(start + 0.1, end - 0.15))]


def extract_frames(video, shot, tmp_dir, ffmpeg):
    frames = []
    for label, seconds in shot_frame_times(shot):
        out = Path(tmp_dir) / f"{shot['shot_id']}_{label}.jpg"
        proc = subprocess.run(
            [str(ffmpeg), "-y", "-hide_banner", "-nostats",
             "-ss", f"{seconds:.3f}", "-i", str(video),
             "-frames:v", "1", "-q:v", "3",
             "-vf", "scale=960:-2", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60)
        if proc.returncode == 0 and out.is_file() \
                and out.stat().st_size > 0:
            frames.append((label, out))
    return frames


def _ask_vlm(prompt, frame_paths, model, request):
    images = [base64.b64encode(Path(p).read_bytes()).decode("ascii")
              for p in frame_paths]
    response = request("POST", "/api/chat", {
        "model": model,
        "messages": [{"role": "user", "content": prompt,
                      "images": images}],
        "stream": False, "format": "json", "think": False,
        "keep_alive": 0,
        "options": {"temperature": 0.2, "num_predict": 400,
                    "num_ctx": 4096},
    }, timeout=180)
    content = (response.get("message") or {}).get("content", "")
    return validate_evaluation(json.loads(content))


def _boost(pres, adjustments):
    """Apply vocabulary boosts inside validate_presentation caps.

    Returns list of human-readable changes.  Only existing
    presentation families are strengthened; nothing new is
    invented and duration/slow breakpoints never move.
    """
    notes = []
    impact = pres.get("impact") if isinstance(
        pres.get("impact"), dict) else None
    for name in adjustments:
        if name == "boost_bloom" and isinstance(
                pres.get("glow"), dict):
            glow = pres["glow"]
            new = min(0.25, round(glow["kill_boost"] + 0.04, 4))
            if new > glow["kill_boost"]:
                notes.append(
                    f"bloom {glow['kill_boost']:.2f}->{new:.2f}")
                glow["kill_boost"] = new
        elif name == "increase_contrast" and impact:
            new = min(0.17, round(
                impact["contrast_boost"] + 0.03, 4))
            if new > impact["contrast_boost"]:
                notes.append("contrast+")
                impact["contrast_boost"] = new
        elif name == "more_saturation" and impact:
            new = min(0.6, round(
                impact["saturation_boost"] + 0.10, 4))
            if new > impact["saturation_boost"]:
                notes.append("saturation+")
                impact["saturation_boost"] = new
        elif name == "stronger_flash" and impact:
            new = min(0.10, round(
                impact["brightness_boost"] + 0.02, 4))
            if new > impact["brightness_boost"]:
                notes.append("flash+")
                impact["brightness_boost"] = new
        elif name == "stronger_zoom" and impact:
            new = min(0.11, round(impact["zoom"] + 0.02, 4))
            if new > impact["zoom"]:
                notes.append("zoom+")
                impact["zoom"] = new
            beat = pres.get("beat_motion")
            if isinstance(beat, dict):
                beat["zoom"] = min(0.05, round(
                    beat.get("zoom", 0) + 0.01, 4))
        elif name == "stronger_shake" and isinstance(
                pres.get("shake"), dict):
            new = min(1.5, round(pres["shake"]["scale"] + 0.25, 4))
            if new > pres["shake"]["scale"]:
                notes.append("shake+")
                pres["shake"]["scale"] = new
    return notes


def apply_feedback(styles, evaluations, rows_by_id):
    """Boost weak shots in a copy of styles.

    Returns (new_styles, changed_ids, notes_by_id).  Quiet
    shots and shots already scoring well are untouched, so a
    critic pass can only strengthen, never restyle.
    """
    new_styles = copy.deepcopy(styles)
    changed, notes_by_id = [], {}
    for shot_id, evaluation in (evaluations or {}).items():
        row = rows_by_id.get(shot_id) or {}
        if row.get("tier") == "quiet":
            continue
        if min(evaluation[key] for key in SCORE_KEYS) > WEAK_SCORE:
            continue
        style = new_styles.get(shot_id)
        pres = (style or {}).get("presentation")
        if not isinstance(pres, dict):
            continue
        notes = _boost(pres, evaluation["adjustments"])
        if notes:
            changed.append(shot_id)
            notes_by_id[shot_id] = notes
    return new_styles, changed, notes_by_id


def critic_round(plan, styles, candidate, ffmpeg, *,
                 model="ornith-1.5:9b", request=None,
                 progress=lambda _s: None):
    """Evaluate the rendered candidate; return boosted styles.

    Returns (styles, report).  On any failure the original
    styles come back unchanged with the reason recorded --
    the finished montage is never sacrificed to the critic.
    """
    report = {"tool": "video_critic", "model": model,
              "status": "SKIPPED", "evaluations": {},
              "changed_shots": []}
    if request is None:
        from .direction import _request
        request = _request
    rows_by_id = {row.get("shot_id"): row for row in
                  ((plan.get("auto_judgment") or {}).get("shots")
                   or [])}
    shots = [s for s in plan.get("shots") or []
             if (rows_by_id.get(s.get("shot_id")) or {}).get(
                 "tier") != "quiet"]
    if not shots or not Path(candidate).is_file():
        report["reason"] = "no_evaluable_shots"
        return styles, report
    try:
        entries = request("GET", "/api/tags", timeout=5).get("models")
        if not isinstance(entries, list) or not any(
                isinstance(x, dict) and x.get("name") == model
                for x in entries):
            report["status"] = "MODEL_NOT_INSTALLED"
            progress("映像評価AI：モデル未導入のため省略します")
            return styles, report
        evaluations = {}
        with tempfile.TemporaryDirectory(
                prefix="montage-critic-") as tmp:
            for shot in shots:
                frames = extract_frames(
                    candidate, shot, tmp, ffmpeg)
                if not frames:
                    continue
                prompt = build_critic_prompt(
                    shot, rows_by_id.get(shot["shot_id"]),
                    [label for label, _ in frames])
                try:
                    evaluation = _ask_vlm(
                        prompt, [p for _, p in frames],
                        model, request)
                except Exception as exc:
                    progress(
                        "映像評価AI："
                        f"{shot['shot_id']} 評価失敗"
                        f"（{type(exc).__name__}）")
                    continue
                if evaluation:
                    evaluations[shot["shot_id"]] = evaluation
                    progress(
                        f"映像評価AI：{shot['shot_id']} "
                        f"派手さ{evaluation['vividness']:.0f}／"
                        f"色{evaluation['color_harmony']:.0f}／"
                        f"動き{evaluation['motion_energy']:.0f}"
                        + (f"（{evaluation['reason']}）"
                           if evaluation["reason"] else ""))
        report["evaluations"] = evaluations
        if not evaluations:
            report["status"] = "NO_EVALUATION"
            return styles, report
        new_styles, changed, notes = apply_feedback(
            styles, evaluations, rows_by_id)
        report["changed_shots"] = changed
        report["boosts"] = notes
        report["status"] = "USED" if changed else "USED_NO_CHANGE"
        if changed:
            progress(
                "映像評価AI：弱いショットを強めて再制作します（"
                + "、".join(changed) + "）")
        return new_styles, report
    except Exception as exc:
        report["status"] = "UNAVAILABLE"
        report["reason"] = type(exc).__name__
        progress("映像評価AI：使えなかったためそのまま完成します"
                 f"（{type(exc).__name__}）")
        return styles, report
