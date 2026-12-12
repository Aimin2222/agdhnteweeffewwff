"""Rule-based automatic judgment for effects (combined design step 4).

Pure logic, no tkinter and no AI model.  ``prepare()`` attaches the
structured judgment to every plan as ``plan["auto_judgment"]`` so the
same calculation is visible in the draft preview, the production log
and the manifest.  A later AI judgment layer can read and edit this
structure (per-shot inputs, tier, effects and reasons) without
changing the plan schema; when AI is unavailable or fails, this
rule-based result is the fallback.

Inputs are only numbers already in the plan: BPM / tempo map, the
music energy curve at each shot anchor, climax alignment, kill /
assist counts, shot position and output orientation.  No video
content, lyrics or genre understanding is claimed (design 4.4).
"""
from __future__ import annotations

from .direction import EFFECT_DEFAULTS, shot_style, validate_style, with_effects
from .planner import FPS, PlanError, number
from .presentation import build_presentation

AUTO_EFFECTS_NAME = "おまかせ"
SCHEMA = "AC_MONTAGE_AUTO_JUDGMENT_V1"
MAX_EFFECTS_PER_SHOT = 4
TIERS = ("quiet", "medium", "hot")
TIER_LABELS = {"quiet": "静か", "medium": "中程度", "hot": "強い"}


def _clamp01(value):
    return max(0.0, min(1.0, float(value)))


def _round_effects(effects):
    """Round strengths and enforce the per-shot caps.

    The cap is part of the design promise: even a hot finale never
    stacks every effect.  Strengths never exceed the adopted Trial
    defaults, so auto effects stay inside the manually reachable
    range.
    """
    out = {}
    for name, strength in effects.items():
        if name not in EFFECT_DEFAULTS:
            raise PlanError(f"未対応のエフェクトです：{name}")
        capped = min(float(strength), EFFECT_DEFAULTS[name])
        if capped > 0.001:
            out[name] = round(capped, 2)
    if len(out) > MAX_EFFECTS_PER_SHOT:
        # Deterministic trim: strongest first, name as tie-breaker.
        keep = sorted(out.items(), key=lambda kv: (-kv[1], kv[0]))
        out = dict(sorted(keep[:MAX_EFFECTS_PER_SHOT]))
    return out


def _bpm_at(music_analysis, seconds):
    """BPM of the tempo-map segment covering ``seconds`` (section time)."""
    if not isinstance(music_analysis, dict):
        return None
    tempo_map = music_analysis.get("tempo_map") or []
    bpm = music_analysis.get("bpm")
    for start, segment_bpm in tempo_map:
        try:
            if float(start) <= seconds:
                bpm = segment_bpm
            else:
                break
        except (TypeError, ValueError):
            continue
    try:
        return float(bpm) if bpm is not None else None
    except (TypeError, ValueError):
        return None


def _energy_at(climax_analysis, seconds):
    """Music energy (0..1) at a section-relative time, or None."""
    if not isinstance(climax_analysis, dict):
        return None
    curve = climax_analysis.get("energy") or []
    if not curve:
        return None
    index = int(seconds / 0.5)
    index = max(0, min(len(curve) - 1, index))
    try:
        return _clamp01(curve[index])
    except (TypeError, ValueError):
        return None


def _shot_effects(tier, energy, index, multi_kill, is_final):
    """Tier recipe.  Quiet shots get no strong kill-moment effect;
    hot shots get zoom / colour-shift / glitch, capped at four."""
    # vr_light_leak (full-frame orange colorize) is not used as an
    # automatic accent any more (Aimin 2026-12-11).
    accent = "glint"
    # Per-scene variety (Aimin 2026-12-11: same expression every
    # scene is monotonous): deterministic cycle by scene index so
    # consecutive shots differ in movement, punctuation and grade
    # accents.  Kill-moment effects are gated after the kill in
    # production_render, so none of these hide the kill itself.
    cycle = index % 3
    if tier == "quiet":
        if cycle == 0:
            return _round_effects({
                "vignette_fx": 0.12 + 0.08 * energy,
                accent: 0.12,
            })
        if cycle == 1:
            return _round_effects({accent: 0.22})
        return _round_effects({
            "vignette_fx": 0.18,
            "focus_blur": 0.08,
        })
    if tier == "medium":
        if cycle == 0:
            effects = {
                "motion_camera": 0.15,
                "flash": 0.18 + 0.10 * energy,
                accent: 0.20,
            }
        elif cycle == 1:
            effects = {
                "vignette_fx": 0.16,
                "flash": 0.14 + 0.08 * energy,
                accent: 0.24,
            }
        else:
            effects = {
                "chroma_leak": 0.18,
                "vignette_fx": 0.10,
                accent: 0.18,
            }
        if multi_kill:
            effects["chroma_leak"] = 0.25
        return _round_effects(effects)
    effects = {
        "flash": 0.28 + 0.08 * energy,
        "zoom_blur": 0.25,
        "chroma_leak": 0.30,
    }
    # Finale / multi-kill shots get glitch; other hot shots alternate
    # with radial blur so consecutive shots do not look identical.
    if is_final or multi_kill or index % 2 == 0:
        effects["glitch"] = 0.25
    else:
        effects["radial_blur"] = 0.25
    if is_final:
        # Janetto-style linger: aftermath DOF softening + vignette
        # on the long finale tail (gated after the kill in render).
        effects = {
            "flash": 0.22 + 0.08 * energy,
            "vignette_fx": 0.20,
            "focus_blur": 0.10,
            accent: 0.20,
        }
    return _round_effects(effects)


def build_auto_judgment(plan):
    """Structured per-shot automatic judgment for a prepared plan.

    Deterministic: the same plan always yields the same judgment, so
    preview and production (which both read the plan) agree exactly.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("shots"), list):
        raise PlanError("自動判断にはショット計画が必要です")
    shots = plan["shots"]
    music_analysis = plan.get("music_analysis") or {}
    climax_analysis = plan.get("climax_analysis") or {}
    music_section = plan.get("music_section") or {}
    judged = []
    tier_counts = {tier: 0 for tier in TIERS}
    for index, shot in enumerate(shots):
        events = shot.get("events") or []
        roles = [e.get("role") for e in events if isinstance(e, dict)]
        kill_count = roles.count("kill")
        assist_count = roles.count("assist")
        death_count = roles.count("death")
        anchor_role = next(
            (e.get("role") for e in events
             if isinstance(e, dict) and e.get("id") == shot.get("anchor_event")),
            roles[-1] if roles else "")
        multi_kill = kill_count >= 2
        is_final = index == len(shots) - 1
        position = ("finale" if is_final else
                    "opening" if index == 0 else "middle")
        anchor_seconds = number(shot.get("anchor_output", 0),
                                "anchor_output") / FPS
        energy = _energy_at(climax_analysis, anchor_seconds)
        energy_source = "music_energy_curve"
        if energy is None:
            energy = 0.5
            energy_source = "neutral_default"
        bpm = _bpm_at(music_analysis, anchor_seconds)
        bpm_factor = (_clamp01((bpm - 90.0) / 90.0)
                      if bpm is not None else 0.4)
        score = 0.55 * energy + 0.20 * bpm_factor
        reasons = [f"音楽エネルギー {energy:.2f}"]
        if bpm is not None:
            reasons.append(f"BPM {bpm:.0f}")
        if multi_kill:
            score += 0.18 + 0.04 * min(kill_count - 2, 3)
            reasons.append(f"{kill_count}キルの複数キル")
        if shot.get("climax_aligned"):
            score += 0.12
            reasons.append("盛り上がり（ドロップ）に一致")
        if is_final:
            score += 0.08
            reasons.append("最終ショット")
        motion = (plan.get("scene_motion") or {}).get(shot.get("shot_id"))
        if isinstance(motion, (int, float)) \
                and not isinstance(motion, bool):
            motion = _clamp01(motion)
            # Busy footage already carries energy; calm footage
            # gets a little more presentation help.
            score += (0.5 - motion) * 0.08
            reasons.append(f"映像の動き {motion:.2f}")
        else:
            motion = None
        if anchor_role == "kill":
            score += 0.03
        elif anchor_role == "assist":
            score -= 0.05
            reasons.append("アシスト中心")
        elif anchor_role == "death":
            score -= 0.10
            reasons.append("デスを含む")
        score = round(max(0.0, score), 4)
        tier = ("quiet" if score < 0.38 else
                "medium" if score < 0.62 else "hot")
        tier_counts[tier] += 1
        camera = shot.get("camera") or {}
        keyframes = camera.get("scene_keyframes") or []
        judged.append({
            "shot_id": shot.get("shot_id"),
            "index": index,
            "position": position,
            "is_final": is_final,
            "climax_aligned": bool(shot.get("climax_aligned")),
            "anchor_role": anchor_role,
            "kill_count": kill_count,
            "assist_count": assist_count,
            "death_count": death_count,
            "event_count": len(events),
            "multi_kill": multi_kill,
            "energy": round(energy, 4),
            "energy_source": energy_source,
            "motion": round(motion, 4) if motion is not None else None,
            "bpm": round(bpm, 3) if bpm is not None else None,
            "score": score,
            "tier": tier,
            "tier_label": TIER_LABELS[tier],
            "effects": _shot_effects(tier, energy, index,
                                     multi_kill, is_final),
            "presentation": None,  # filled below (needs the row)
            "reasons": reasons,
            "camera": {
                "multi_kill": multi_kill,
                "max_abs_yaw": max(
                    (abs(float(k.get("yaw", 0))) for k in keyframes
                     if isinstance(k, dict)), default=0.0),
                "max_zoom": max(
                    (float(k.get("zoom", 0)) for k in keyframes
                     if isinstance(k, dict)), default=0.0),
                "policy": ("複数キル：対象を見失わないよう寄りを弱める"
                           if multi_kill else
                           "最終ショット：寄りと動きを少し強める候補"
                           if is_final else "通常の対象ロック"),
            },
        })
        judged[-1]["presentation"] = build_presentation(
            shot, judged[-1], plan.get("beat_frames") or ())
    summary_text = (
        f"エフェクトおまかせ：{len(judged)}ショット"
        f"（静か{tier_counts['quiet']}／中程度{tier_counts['medium']}／"
        f"強い{tier_counts['hot']}、1ショット最大"
        f"{MAX_EFFECTS_PER_SHOT}効果）")
    return {
        "schema": SCHEMA,
        "provider": "RULES",
        "version": 1,
        "editable_by_ai": True,
        "fallback": "RULES",
        "effects_mode": "auto",
        "inputs": {
            "bpm": music_analysis.get("bpm"),
            "tempo_map": music_analysis.get("tempo_map") or [],
            "climax": {
                key: climax_analysis.get(key)
                for key in ("method", "drop_time", "climax_start",
                            "peak_energy", "confidence",
                            "used_for_finale")
            },
            "music_section": {
                key: music_section.get(key)
                for key in ("mode", "start", "duration", "reason")
            },
            "output_mode": plan.get("output_mode", "horizontal"),
        },
        "summary": {
            "shot_count": len(judged),
            "tier_counts": tier_counts,
            "max_effects_per_shot": MAX_EFFECTS_PER_SHOT,
            "text": summary_text,
        },
        "shots": judged,
    }


def auto_judgment_summary(judgment):
    """One-line Japanese summary for logs / status display."""
    if isinstance(judgment, dict):
        text = (judgment.get("summary") or {}).get("text")
        if text:
            return str(text)
    return "エフェクトおまかせ：自動判断の要約がありません"


def styles_for_plan(plan, base_style, *, effects=None, callout=False,
                    effects_auto=False, presentation_model=None,
                    ollama_request=None):
    """Per-shot styles for preview and production (shared calculation).

    Manual mode is exactly the old behaviour: one user-selected
    effects dict merged into the base style for every shot.  Auto
    mode replaces the effects per shot from the plan's structured
    judgment (built here when an older plan does not carry one).
    Returns ``(styles, judgment_or_None)``.
    """
    if effects_auto and effects:
        raise PlanError(
            "エフェクト「おまかせ」と手動エフェクトは同時に指定できません")
    if not effects_auto:
        style = with_effects(base_style, effects, callout)
        return ({s["shot_id"]: shot_style(style, s)
                 for s in plan["shots"]}, None)
    judgment = plan.get("auto_judgment")
    if not isinstance(judgment, dict) \
            or judgment.get("schema") != SCHEMA \
            or len(judgment.get("shots") or []) != len(plan["shots"]):
        judgment = build_auto_judgment(plan)
        plan["auto_judgment"] = judgment
    # Optional local-AI presentation choice.  Enabled only by an
    # explicit model argument or optional_tools config/env; any
    # failure keeps the rule judgment above unchanged.
    from .optional_tools import (choose_presentation_ollama,
                                 optional_config)
    tool_config = optional_config(
        {"optional_tools": (plan.get("optional_tools") or {}).get(
            "config") or {}})
    if presentation_model:
        tool_config["ollama_presentation"] = True
        tool_config["ollama_model"] = presentation_model
    choice, ai_report = choose_presentation_ollama(
        plan, judgment, tool_config, request=ollama_request)
    judgment["ollama_presentation"] = ai_report
    if choice:
        choice_by_id = {row["shot_id"]: row for row in choice}
        judged = []
        for shot, row in zip(plan["shots"], judgment["shots"]):
            picked = choice_by_id[row["shot_id"]]
            row = dict(row)
            row["tier"] = picked["tier"]
            row["tier_label"] = TIER_LABELS[picked["tier"]]
            row["effects"] = _shot_effects(
                picked["tier"], row.get("energy", 0.5),
                row.get("index", 0), bool(row.get("multi_kill")),
                bool(row.get("is_final")))
            row["presentation"] = build_presentation(
                shot, row, plan.get("beat_frames") or (),
                grade_name=picked["grade"],
                transition=picked["transition"],
                callout_scale=picked["callout_scale"])
            row["reasons"] = list(row.get("reasons") or []) + [
                "ローカルAIが演出を選択"]
            judged.append(row)
        judgment["shots"] = judged
        judgment["provider"] = "OLLAMA_PRESENTATION_RULE_FALLBACK"
        plan["auto_judgment"] = judgment
    by_id = {row["shot_id"]: row for row in judgment["shots"]}
    styles = {}
    for shot in plan["shots"]:
        style = shot_style(base_style, shot)
        row = by_id.get(shot["shot_id"])
        if row is None:
            raise PlanError("自動判断とショット計画の対応が合いません")
        style["effects"] = _round_effects(dict(row.get("effects") or {}))
        presentation = row.get("presentation")
        if presentation:
            style["presentation"] = presentation
            if presentation.get("callout"):
                style["callout"] = True
        if callout:
            style["callout"] = True
        styles[shot["shot_id"]] = validate_style(style)
    return styles, judgment
