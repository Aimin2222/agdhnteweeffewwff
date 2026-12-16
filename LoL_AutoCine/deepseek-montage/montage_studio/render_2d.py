"""2D version renderer: recording-only montage (fix90).

Wraps existing render_final_mp4 but:
- Consumes canonical plan (source_2d per shot)
- Runs critic on 2D output
- Returns critic_scores for shared plan
"""
from __future__ import annotations

from pathlib import Path


def render_version_2d(plan, out_2d, cfg, progress=print):
    """Render 2D montage + run critic.

    Returns: critic_scores dict {shot_id: {vividness, ...}}
    """
    # Adapt canonical plan -> legacy shot format for existing
    # render_final_mp4 (which expects start/end/anchor_time).
    legacy_plan = _canonical_to_legacy(plan)
    # Run existing render pipeline
    from .one_click import (
        render_final_mp4, solve_camera_for_shots, _snap)
    # Camera solve (for 2D, this affects nothing directly but
    # is needed for the critic task context)
    legacy_plan = solve_camera_for_shots(legacy_plan, cfg)
    # Render
    final = render_final_mp4(
        legacy_plan, legacy_plan["_source_video_for_2d"],
        legacy_plan["_audio_file"],
        out_2d, cfg, progress)
    # Run critic on 2D output (once)
    critic_scores = {}
    if cfg.get("critic_enabled", True):
        from . import video_critic
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            shots_updated, changed = \
                video_critic.critic_round(
                    plan, final, cfg, Path(tmp),
                    progress=progress)
            # Collect evaluations from each shot's ai_reasons
            # (already applied to plan shots)
            for shot in shots_updated["shots"]:
                reasons = shot.get("ai_reasons") or []
                vlm_reasons = [
                    r for r in reasons if r.startswith("VLM評価")]
                if vlm_reasons:
                    critic_scores[shot["shot_id"]] = {
                        "applied": True,
                        "reason": vlm_reasons[-1][:200],
                    }
    return critic_scores


def _canonical_to_legacy(plan):
    """Convert canonical plan to legacy shot format for
    existing render_final_mp4 compatibility."""
    legacy_shots = []
    first_source = None
    for shot in plan["shots"]:
        s2d = shot.get("source_2d") or {}
        if s2d.get("file") and first_source is None:
            first_source = s2d["file"]
        legacy_shots.append({
            "shot_id": shot["shot_id"],
            "events": [{"type": "kill",
                         "time": shot["kill_game_time"]}],
            "start": s2d.get("ss", 0.0),
            "end": s2d.get("ss", 0.0) + s2d.get("dur", 6.2),
            "anchor_time": (s2d.get("ss", 0.0)
                             + shot["pre_duration"]),
            "kill_time": shot["kill_game_time"],
            "output_start": shot["output_start"],
            "output_end": shot["output_end"],
            "is_finale": shot["is_finale"],
            "skillshot": shot["skillshot"],
            "multi_kill_count": shot["multi_kill_count"],
            "multi_kill": shot["multi_kill"],
            "camera": shot.get("camera", {}),
            "speed_ramp": shot.get("speed_ramp",
                                     {"segments": []}),
            # AI fields copied
            **{k: v for k, v in shot.items()
               if k.startswith("ai_")},
        })
    legacy = {
        "shots": legacy_shots,
        "music": plan["music"],
        "config": plan["config"],
        "_source_video_for_2d": first_source or "",
        "_audio_file": plan.get("_audio_file", ""),
    }
    return legacy