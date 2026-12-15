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
from .planner import (FPS, PlanError, evaluate_plan_quality,
                      number, shot_strength)
from .presentation import build_presentation

AUTO_EFFECTS_NAME = "おまかせ"
SCHEMA = "AC_MONTAGE_AUTO_JUDGMENT_V1"
MAX_EFFECTS_PER_SHOT = 2  # fix44: accents total <=2
# fix48 rationing (other-games research): slow/zoom/freeze
# accents total at most 3 places in the whole video.
MAX_RATIONED_ACCENTS = 3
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


def _shot_effects(tier, energy, index, multi_kill, is_final,
                  bpm=None):
    """One punctuation effect chosen for the music/scene (fix44).

    Aimin's vocabulary, FFmpeg-feasible subset: flash, chroma
    leak, zoom/radial blur, spin, film burn, glint, focus blur,
    light leak.  Fast music gets motion punctuation (zoom/spin),
    slow music gets light punctuation (flash/chroma/film burn);
    quiet shots stay almost clean.  Exactly one effect per shot
    here -- presentation accents share the same <=2 budget in
    styles_for_plan, so nothing stacks.
    """
    cycle = index % 3
    if tier == "quiet":
        if cycle == 1:
            return _round_effects({"glint": 0.10})
        if cycle == 2:
            return _round_effects({"focus_blur": 0.10})
        return {}
    fast = bpm is not None and bpm >= 140
    if tier == "medium":
        # fix46: spin/wiggle/film_burn removed from auto menu
        # (not in lolnam/janetto references); manual plans can
        # still render them.
        menu = (("zoom_blur", 0.14), ("glint", 0.15),
                ("chroma_leak", 0.10),
                ("vr_light_leak", 0.14), ("flash", 0.14)) if fast \
            else (("flash", 0.14), ("glint", 0.15),
                  ("chroma_leak", 0.10),
                  ("focus_blur", 0.12), ("vr_light_leak", 0.14))
        name, strength = menu[index % len(menu)]
        return _round_effects(
            {name: strength * (0.8 + 0.4 * energy)})
    # Hot: finale keeps its single flash; the rest rotate by BPM.
    if is_final:
        return _round_effects({"flash": 0.18})
    menu = (("zoom_blur", 0.18),
            ("flash", 0.18), ("chroma_leak", 0.12),
            ("radial_blur", 0.14)) if fast \
        else (("flash", 0.18), ("chroma_leak", 0.12),
              ("zoom_blur", 0.16),
              ("glint", 0.18))
    name, strength = menu[index % len(menu)]
    return _round_effects({name: strength})

def _attach_slow_judgment(row):
    """Mirror the presentation's slow judgment onto the row.

    The judgment (applied or not, placement, Japanese reason +
    codes) is recorded in the plan both inside the presentation
    (so it travels into the style) and on the judgment row /
    reasons (so preview, log and manifest readers see it without
    digging).  Re-attaching replaces the previous slow reason.
    """
    judgment = (row.get("presentation") or {}).get("slow_judgment")
    row["slow_judgment"] = judgment
    reasons = [r for r in row.get("reasons") or []
               if not r.startswith(("スローあり", "スローなし"))]
    if judgment:
        reasons.append(judgment["reason"])
    row["reasons"] = reasons


def _apply_rationing(judged):
    """Keep slow/zoom accents to 3 places per video (fix48).

    Candidates ranked by scene score with opening/finale bonus
    (wave composition: opening second-best, closing best).
    Removed accents are recorded in presentation selection.
    """
    candidates = []
    for row in judged:
        pres = row.get("presentation") or {}
        bonus = (0.25 if row.get("is_final") else 0.0) + \
            (0.15 if row.get("position") == "opening" else 0.0)
        if "speed" in pres:
            # fix56: slow is never blanket.  Quiet ordinary
            # shots are not slow candidates at all (0153 had
            # slow on 3 of 4 shots); finale/multi/climax keep
            # eligibility regardless of tier.
            eligible = True  # fix75 slow on every kill
            candidates.append((row["score"] + bonus + 0.05,
                               row, "slow", eligible))
        if "beat_motion" in pres:
            candidates.append((row["score"] + bonus,
                               row, "zoom", True))
    candidates.sort(key=lambda c: -c[0])
    # Total accents <=3 (fix48) and slow alone <= ceil(n/3):
    # at most one slow per three shots, strongest scenes first.
    slow_budget = max(1, len(judged))  # fix75
    kept = set()
    slow_kept = 0
    for _score, row, name, eligible in candidates:
        if not eligible or (name != "slow" and len(kept) >= MAX_RATIONED_ACCENTS):
            continue
        if name == "slow" and slow_kept >= slow_budget:
            continue
        kept.add((id(row), name))
        if name == "slow":
            slow_kept += 1
    removed = 0
    for _score, row, name, _eligible in candidates:
        if (id(row), name) in kept:
            continue
        pres = row["presentation"]
        if name == "slow" and "speed" in pres:
            pres.pop("speed", None)
            if pres.get("slow_judgment"):
                from .presentation import _slow_not_applied
                pres["slow_judgment"] = _slow_not_applied(
                    pres["slow_judgment"], "rationing")
            removed += 1
        elif name == "zoom" and "beat_motion" in pres:
            pres.pop("beat_motion", None)
            removed += 1
        selection = pres.get("selection") or {}
        chosen = [c for c in selection.get("chosen") or []
                  if c != name]
        dropped = list(selection.get("dropped") or [])
        if name not in dropped:
            dropped.append(name)
        selection["chosen"] = chosen
        selection["dropped"] = dropped
        selection["reason"] = (
            (selection.get("reason") or "")
            + "／緩急配給制で除外（動画合計3か所まで）")[:240]
        pres["selection"] = selection
        _attach_slow_judgment(row)
    return {"budget": MAX_RATIONED_ACCENTS,
            "slow_budget": slow_budget,
            "candidates": len(candidates),
            "kept": len(kept),
            "removed": removed}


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
    # fix56 P4 context: relative energy (a uniformly loud song
    # must not make every shot "hot"), differentiated strength
    # and the octave-corrected BPM (0153: 200 -> 100) so score,
    # effects and slow judgement use the musical tempo.
    _energies = []
    for _shot in shots:
        _e = _energy_at(climax_analysis,
                        number(_shot.get("anchor_output", 0),
                               "anchor_output") / FPS)
        _energies.append(0.5 if _e is None else _e)
    _sorted_e = sorted(_energies)
    _median_energy = (_sorted_e[len(_sorted_e) // 2]
                      if _sorted_e else 0.5)
    _octave = ((plan.get("beat_alignment") or {})
               .get("octave_tempo") or {})
    _chosen = _octave.get("chosen_bpm") if _octave.get("halved") else None
    _effective_bpm = (_chosen if isinstance(_chosen, (int, float))
                      and 40.0 <= _chosen <= 220.0 else None)
    if not _effective_bpm:
        # Music BPM may still carry the pre-halving value while
        # the plan beats are already halved; trust the beats.
        _bf = plan.get("beat_frames") or []
        _gaps = sorted(b - a for a, b in zip(_bf, _bf[1:]) if b > a)
        _raw_bpm = music_analysis.get("bpm")
        if _gaps and isinstance(_raw_bpm, (int, float)) \
                and _raw_bpm > 160:
            _beat_bpm = 60.0 * FPS / _gaps[len(_gaps) // 2]
            # Only a plausible half-tempo counts: beat_frames may
            # hold downbeats (gap ~2.4s -> ~25 BPM), which is not
            # a tempo and broke slow-judgment validation (fix57).
            if 40.0 <= _beat_bpm <= 220.0 \
                    and _raw_bpm * 0.35 <= _beat_bpm < _raw_bpm * 0.65:
                _effective_bpm = round(_beat_bpm, 3)
    _strengths = []
    _prev_kill = None
    for _i, _shot in enumerate(shots):
        _events = [e for e in (_shot.get("events") or [])
                   if isinstance(e, dict)]
        if isinstance(_shot.get("strength"), (int, float)):
            _strengths.append(float(_shot["strength"]))
        else:
            _strengths.append(shot_strength(
                [e.get("role") for e in _events],
                [e.get("match_time") for e in _events
                 if isinstance(e.get("match_time"), (int, float))],
                index=_i, total=len(shots),
                is_finale=_i == len(shots) - 1,
                prev_kill_time=_prev_kill))
        _kt = [e["match_time"] for e in _events
               if e.get("role") == "kill"
               and isinstance(e.get("match_time"), (int, float))]
        if _kt:
            _prev_kill = max(_kt)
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
        bpm_raw = _bpm_at(music_analysis, anchor_seconds)
        bpm = _effective_bpm if _effective_bpm else bpm_raw
        bpm_factor = (_clamp01((bpm - 90.0) / 90.0)
                      if bpm is not None else 0.4)
        score = 0.55 * energy + 0.20 * bpm_factor
        # Relative energy + strength + position ramp: shots in
        # the same song must discriminate (0153: all "hot",
        # strength all 2.01).
        score += 0.18 * (energy - _median_energy)
        score += max(-0.10, min(0.25,
                                (_strengths[index] - 2.0) * 0.06))
        if len(shots) > 1:
            score += 0.05 * index / (len(shots) - 1)
        reasons = [f"音楽エネルギー {energy:.2f}"]
        if bpm is not None:
            reasons.append(f"BPM {bpm:.0f}")
        if _effective_bpm and bpm_raw and bpm_raw != bpm:
            reasons.append(
                f"倍テンポ補正（検出BPM {bpm_raw:.0f}→{bpm:.0f}）")
        reasons.append(f"場面強度 {_strengths[index]:.2f}")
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
            "bpm_raw": (round(bpm_raw, 3)
                        if bpm_raw is not None else None),
            "strength": _strengths[index],
            "score": score,
            "tier": tier,
            "tier_label": TIER_LABELS[tier],
            "effects": _shot_effects(tier, energy, index,
                                     multi_kill, is_final, bpm),
            "presentation": None,  # filled below (needs the row)
            "slow_judgment": None,  # filled below (fix35-D)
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
    # fix56 contrast enforcement: never all-hot / all-same.
    # Hot is capped at half the shots (finale always hot when
    # it has a kill and is the strongest); weakest hot shots
    # step down to medium, and with >=4 shots the weakest
    # ordinary shot steps to quiet so 緩急 actually exists.
    if len(judged) >= 3:
        finale_row = judged[-1]
        if finale_row["kill_count"] >= 1:
            others = [r["score"] for r in judged[:-1]]
            if others and finale_row["score"] <= max(others):
                finale_row["score"] = round(max(others) + 0.05, 4)
                finale_row["reasons"].append(
                    "フィナーレを最強に調整")
            finale_row["tier"] = "hot"
            finale_row["tier_label"] = TIER_LABELS["hot"]
        hot_cap = max(1, (len(judged) + 1) // 2)
        hot_rows = sorted(
            (r for r in judged if r["tier"] == "hot"
             and not r["is_final"]),
            key=lambda r: r["score"])
        excess = (len(hot_rows) + (1 if finale_row["tier"] == "hot"
                                   else 0) - hot_cap)
        for row in hot_rows[:max(0, excess)]:
            row["tier"] = "medium"
            row["tier_label"] = TIER_LABELS["medium"]
            row["reasons"].append("強弱のため中程度に調整")
        if len(judged) >= 4 and all(
                r["tier"] != "quiet" for r in judged):
            weakest = min((r for r in judged if not r["is_final"]),
                          key=lambda r: r["score"], default=None)
            if weakest is not None and weakest["tier"] == "medium":
                weakest["tier"] = "quiet"
                weakest["tier_label"] = TIER_LABELS["quiet"]
                weakest["reasons"].append(
                    "強弱のため静かな接近に調整")
    tier_counts = {tier: 0 for tier in TIERS}
    for index, (shot, row) in enumerate(zip(shots, judged)):
        tier_counts[row["tier"]] += 1
        row["effects"] = _shot_effects(
            row["tier"], row["energy"], index,
            row["multi_kill"], row["is_final"], row["bpm"])
        # Quiet approach -> kill acceleration input for the
        # presentation/render layers.
        row["dynamics"] = {
            "approach": "quiet" if row["tier"] == "quiet"
            else "building",
            "kill_accent": row["tier"],
            "finale_strongest": bool(row["is_final"]),
        }
        row["presentation"] = build_presentation(
            shot, row, plan.get("beat_frames") or (),
            downbeat_frames=plan.get("downbeat_frames") or ())
        _attach_slow_judgment(row)
    rationing = _apply_rationing(judged)
    slow_count = sum(1 for row in judged
                     if (row.get("slow_judgment") or {}).get("applied"))
    summary_text = (
        f"エフェクトおまかせ：{len(judged)}ショット"
        f"（静か{tier_counts['quiet']}／中程度{tier_counts['medium']}／"
        f"強い{tier_counts['hot']}、スロー{slow_count}ショット、"
        f"1ショット最大{MAX_EFFECTS_PER_SHOT}効果）")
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
            "slow_shot_count": slow_count,
            "tier_counts": tier_counts,
            "max_effects_per_shot": MAX_EFFECTS_PER_SHOT,
            "rationing": rationing,
            "text": summary_text,
        },
        "quality": evaluate_plan_quality(
            plan, {"shots": judged}),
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
    if not choice:
        # No AI this run: drop any stale AI camera from an
        # earlier plan reuse so filming stays rule-chosen.
        for shot in plan["shots"]:
            shot.pop("ai_camera", None)
            shot.pop("ai_camera_preset", None)
    if choice:
        choice_by_id = {row["shot_id"]: row for row in choice}
        # fix81: resolve AI camera presets BEFORE filming (this
        # runs in the pre-filming design phase; capture reads
        # shot["ai_camera"]).  Orbit direction is unified across
        # shots in plan order -- never reversed (janetto).
        from .camera_presets import resolve_preset
        orbit_sign = 0
        for shot in plan["shots"]:
            picked_cam = choice_by_id[shot["shot_id"]].get(
                "camera_preset")
            resolved = (resolve_preset(picked_cam,
                                       orbit_sign=orbit_sign)
                        if picked_cam else None)
            if resolved:
                cam_style, cam_params, cam_record = resolved
                orbit_sign = cam_record["orbit_sign"] or orbit_sign
                shot["ai_camera_preset"] = picked_cam
                shot["ai_camera"] = {
                    **cam_record, "params": cam_params}
            else:
                shot.pop("ai_camera", None)
                shot.pop("ai_camera_preset", None)
        judged = []
        for shot, row in zip(plan["shots"], judgment["shots"]):
            picked = choice_by_id[row["shot_id"]]
            row = dict(row)
            row["tier"] = picked["tier"]
            row["tier_label"] = TIER_LABELS[picked["tier"]]
            row["effects"] = _shot_effects(
                picked["tier"], row.get("energy", 0.5),
                row.get("index", 0), bool(row.get("multi_kill")),
                bool(row.get("is_final")), row.get("bpm"))
            row["presentation"] = build_presentation(
                shot, row, plan.get("beat_frames") or (),
                transition=picked["transition"],
                ai_lut=picked.get("lut"),
                ai_punch=picked.get("punch"),
                ai_slow_min_speed=picked.get("slow_min_speed"),
                ai_transition_seconds=picked.get(
                    "transition_seconds"),
                ai_bloom_opacity=picked.get("bloom_opacity"),
                ai_shake=picked.get("shake"),
                ai_flash_brightness=picked.get(
                    "flash_brightness"),
                ai_beat_accent=picked.get("beat_accent"),
                downbeat_frames=plan.get("downbeat_frames") or ())
            row["ai_choice"] = {
                key: picked.get(key) for key in (
                    "tier", "lut", "transition",
                    "transition_seconds", "punch",
                    "slow_min_speed", "camera_preset",
                    "bloom_opacity", "shake",
                    "flash_brightness", "beat_accent")}
            if shot.get("ai_camera"):
                row["ai_camera"] = shot["ai_camera"]
            _attach_slow_judgment(row)
            row["reasons"] = list(row.get("reasons") or []) + [
                "ローカルAIが演出とカメラを選択（tier/LUT/パンチ/転換/スロー/カメラ）"]
            judged.append(row)
        judgment["shots"] = judged
        if isinstance(judgment.get("summary"), dict):
            judgment["summary"]["slow_shot_count"] = sum(
                1 for row in judged
                if (row.get("slow_judgment") or {}).get("applied"))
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
        # fix44: presentation accents + punctuation effect share
        # one budget (<=2).  When slow/zoom/callout/duck already
        # fill it, the flash/glint punctuation is dropped instead
        # of stacking a third accent on the kill.
        selection = (presentation or {}).get("selection") or {}
        punctuation = {"flash", "chroma_leak", "zoom_blur",
                       "radial_blur", "spin_motion", "film_burn"}
        if punctuation & set(style["effects"]) \
                and len(selection.get("chosen") or []) \
                >= int(selection.get("budget") or 2):
            style["effects"] = {
                k: v for k, v in style["effects"].items()
                if k not in punctuation}
            row["reasons"] = list(row.get("reasons") or []) + [
                "演出を絞るためエフェクト強調は省略"]
        if presentation:
            style["presentation"] = presentation
            if presentation.get("callout"):
                style["callout"] = True
        if callout:
            style["callout"] = True
        styles[shot["shot_id"]] = validate_style(style)
    return styles, judgment


# fix73: QA-degraded shots keep their footage with weaker
# presentation (DeepSeek degraded mode).  Punctuation
# effects that amplify camera jerk are dropped; LUT/grade
# and the basic camera work stay.
DEGRADED_DROP_EFFECTS = frozenset({
    "flash", "chroma_leak", "zoom_blur", "radial_blur",
    "spin_motion", "film_burn", "glitch", "kaleidoscope",
    "mirror", "slice", "wiggle", "shake"})


def _take_degraded(qa):
    if not isinstance(qa, dict):
        return False
    if qa.get("degraded"):
        return True
    seq = qa.get("sequence_camera") or {}
    return bool(isinstance(seq, dict)
                and seq.get("camera_qa_degraded"))


def weaken_degraded_styles(styles, captures):
    """Drop jerk-amplifying effects on QA-degraded shots.

    ``captures`` is the capture result mapping shot_id ->
    {video, audio, qa}.  Returns (styles, weakened_ids);
    non-degraded styles are returned unchanged (same
    objects), so normal output hashes do not move."""
    weakened = []
    out = dict(styles or {})
    for shot_id, take in (captures or {}).items():
        if shot_id not in out or not isinstance(take, dict):
            continue
        if not _take_degraded(take.get("qa")):
            continue
        style = dict(out[shot_id])
        effects = dict(style.get("effects") or {})
        kept = {k: v for k, v in effects.items()
                if k not in DEGRADED_DROP_EFFECTS}
        if kept != effects:
            if kept:
                style["effects"] = kept
            else:
                style.pop("effects", None)
        pres = style.get("presentation")
        # beat_motion punch dropped; "speed" (slow-mo
        # breakpoints) is kept -- removing it would desync
        # the planned shot duration.
        if isinstance(pres, dict) and "beat_motion" in pres:
            pres = dict(pres)
            pres.pop("beat_motion", None)
            style["presentation"] = pres
        out[shot_id] = validate_style(style)
        weakened.append(shot_id)
    return out, weakened
