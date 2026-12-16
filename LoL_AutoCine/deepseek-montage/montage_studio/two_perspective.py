"""Two-perspective montage generation (fix92).

Critical change: plan["replay_dir"] is saved so render_3d
can find .rofl even if source_3d is empty.
"""
from __future__ import annotations

import time
from pathlib import Path

from .one_click import (
    analyze_music, extract_replay_events, select_music_segment,
    _adapt_for_short_music, DEFAULT_CONFIG)
from .ai_director import apply_ai_director
from .shared_plan import (
    build_canonical_plan, attach_sources_2d,
    attach_sources_3d)


def generate_both(replay_dir, recording_dir, audio_file,
                   out_dir, config=None, progress=print):
    cfg = dict(DEFAULT_CONFIG)
    if config:
        cfg.update(config)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    timings = {}
    t0 = time.monotonic()

    # Stage A: Shared prepare
    progress("=== [A] Shared prepare ===")
    t1 = time.monotonic()
    cfg, adapt_info = _adapt_for_short_music(
        audio_file, cfg, progress)
    analysis = analyze_music(audio_file)
    progress(f"  music: BPM {analysis['bpm']:.0f}, "
             f"{len(analysis['beats'])} beats")

    replay_files = sorted(
        Path(replay_dir).glob("*.rofl")) if replay_dir else []
    recording_files = []
    if recording_dir and Path(recording_dir).is_dir():
        for ext in ("*.mp4", "*.mov", "*.mkv"):
            recording_files.extend(
                Path(recording_dir).glob(ext))
    if not replay_files:
        raise FileNotFoundError(
            f"No .rofl in {replay_dir}")

    all_kills = []
    for rf in replay_files:
        events = extract_replay_events(str(rf))
        kills = [e for e in events if e["type"] == "kill"]
        for k in kills:
            k.setdefault(
                "kill_id",
                f"kill-{rf.stem}-{k['time']:.1f}")
        all_kills.extend(kills)
    all_kills.sort(key=lambda k: k["time"])
    progress(f"  kills: {len(all_kills)} from "
             f"{len(replay_files)} replays")

    mapping = _load_kill_mapping(replay_dir, recording_dir)
    progress(f"  mapping: {len(mapping)} entries")

    segment = select_music_segment(
        analysis, cfg["target_duration_seconds"],
        cfg["climax_position"])
    progress(f"  segment: {segment['start']:.1f}-"
             f"{segment['end']:.1f}s "
             f"({segment['duration']:.1f}s)")

    plan = build_canonical_plan(
        all_kills, mapping, segment, cfg)
    progress(f"  plan: {len(plan['shots'])} shots")

    # fix92: replay_dir を plan に保存（render_3d の fallback 用）
    plan["replay_dir"] = str(replay_dir)
    plan["recording_dir"] = (str(recording_dir)
                              if recording_dir else None)
    plan["_audio_file"] = audio_file

    attach_sources_2d(plan, recording_files)
    attach_sources_3d(plan, replay_files)
    n3d = sum(1 for s in plan["shots"]
              if s.get("source_3d"))
    progress(f"  source_3d: {n3d}/{len(plan['shots'])}")

    plan = apply_ai_director(plan, cfg, progress)
    ai_info = plan.get("ai_director") or {}
    ma_count = sum(1 for s in plan["shots"]
                   if s.get("ai_multiangle"))
    progress(f"  AI: enabled={ai_info.get('enabled')}, "
             f"multiangle={ma_count} shots")
    timings["shared_prepare"] = round(
        time.monotonic() - t1, 2)

    # Stage B: 2D + critic
    progress("=== [B] 2D version + critic ===")
    t1 = time.monotonic()
    from .render_2d import render_version_2d
    out_2d = str(out_dir / "montage_2d.mp4")
    critic_scores = {}
    try:
        critic_scores = render_version_2d(
            plan, out_2d, cfg, progress)
    except Exception as exc:
        progress(f"  [2D] failed: "
                 f"{type(exc).__name__}: {exc}")
        critic_scores = {}
    timings["render_2d"] = round(
        time.monotonic() - t1, 2)
    if critic_scores:
        _apply_critic_to_shared(
            plan, critic_scores, progress)
        progress(f"  critic: {len(critic_scores)} scores "
                 f"written to shared plan")

    # Stage C: 3D (replayonly)
    progress("=== [C] 3D version (replayonly, Replay API) ===")
    t1 = time.monotonic()
    out_3d = str(out_dir / "montage_replay_only.mp4")
    three_d_error = None
    try:
        from .render_3d import render_version_3d
        out_3d = render_version_3d(
            plan, out_3d, cfg, progress)
    except Exception as exc:
        three_d_error = f"{type(exc).__name__}: {exc}"
        progress(f"  [3D] failed: {three_d_error}")
    timings["render_3d"] = round(
        time.monotonic() - t1, 2)
    timings["total"] = round(time.monotonic() - t0, 2)
    progress(f"=== Done. Timings: {timings} ===")

    result = {
        "2d": out_2d,
        "shared_plan": plan,
        "timings": timings,
        "adaptation": adapt_info,
        "critic_scores": critic_scores,
    }
    if three_d_error:
        result["3d"] = None
        result["3d_error"] = three_d_error
    else:
        result["3d"] = out_3d
    return result


def _load_kill_mapping(replay_dir, recording_dir):
    """Kill->recording mapping. Placeholder; user wires this."""
    try:
        from .killscene_mapping import load_mappings
        return load_mappings(replay_dir, recording_dir)
    except ImportError:
        return {}
    except Exception:
        return {}


def _apply_critic_to_shared(plan, critic_scores, progress):
    from .video_critic import apply_critic_feedback
    evaluations = {sid: ev
                   for sid, ev in critic_scores.items()}
    apply_critic_feedback(
        plan, evaluations, plan["config"], progress)