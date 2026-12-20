"""3D version renderer: pure replayonly via Replay API (fix92).

Films .rofl via LoL Client Replay API (replay_film.py).
- source_3d.replay (.rofl) -> Replay API filming
- source_3d.video (.mp4)   -> use pre-recorded (optional)
- neither -> shot excluded from 3D version

NO 2D fallback (replayonly is pure 3D).
Failed shots are EXCLUDED (not placeholder).
Multiangle: native-res, no text, no grain.
"""
from __future__ import annotations

import subprocess
import tempfile
import time
from pathlib import Path

FFMPEG = "ffmpeg"


def render_version_3d(plan, out_3d, cfg, progress=print):
    """Pure 3D render. Failed shots excluded."""
    from .replay_film import is_api_alive

    shots = plan["shots"]
    music = plan["music"]
    fps = cfg["fps"]
    w, h = cfg["resolution"]
    bar = cfg["cinema_bar_fraction"]

    # ---- Resolve 3D sources ----
    # Fallback: plan["replay_dir"] から .rofl を探す
    replay_dir = plan.get("replay_dir")
    fallback_rofl = None
    if replay_dir and Path(replay_dir).is_dir():
        rofls = sorted(Path(replay_dir).glob("*.rofl"))
        if rofls:
            fallback_rofl = str(rofls[0])

    filmable = []
    for s in shots:
        src = s.get("source_3d") or {}
        replay = src.get("replay") or src.get("file") or fallback_rofl
        video = src.get("video")
        if replay and Path(replay).is_file():
            # ss/dur を補完
            ss = src.get("ss")
            if ss is None:
                kill_game = s.get("kill_game_time", 0.0) or 0.0
                pre = s.get("pre_duration", 5.0)
                ss = max(0.0, float(kill_game) - float(pre))
            dur = src.get("dur")
            if dur is None:
                dur = (s.get("pre_duration", 5.0)
                       + s.get("post_duration", 1.2))
            s["source_3d"] = {
                "replay": replay,
                "ss": round(float(ss), 3),
                "dur": round(float(dur), 3),
            }
            s["_3d_mode"] = "replay_api"
            filmable.append(s)
        elif video and Path(video).is_file():
            s["source_3d"] = {
                "video": video,
                "ss": src.get("ss", 0.0),
                "dur": src.get("dur",
                               s.get("pre_duration", 5.0)
                               + s.get("post_duration", 1.2)),
            }
            s["_3d_mode"] = "prerecorded"
            filmable.append(s)

    progress(f"  filmable (has .rofl or .mp4): "
             f"{len(filmable)}/{len(shots)}")
    if not filmable:
        raise RuntimeError(
            "3D: 撮影可能なショットが0です。"
            "リプレイフォルダに .rofl を置いてください "
            "(source_3d.replay または source_3d.video が必要)")

    needs_api = any(s.get("_3d_mode") == "replay_api"
                    for s in filmable)
    if needs_api and not is_api_alive():
        raise RuntimeError(
            "Replay API が起動していません。"
            "LoLクライアントを起動し、設定→リプレイ→"
            "「Replay APIを有効にする」をONにして"
            "任意のリプレイを開いてから再実行してください。")

    # ---- Phase 1: Sequential filming ----
    t0 = time.monotonic()
    filmed = {}
    failed_ids = []
    for i, shot in enumerate(filmable):
        sid = shot["shot_id"]
        progress(f"  [3D filming] {sid} "
                 f"({i + 1}/{len(filmable)})")
        result = _film_one_shot_3d(shot, cfg, progress)
        if result is None:
            failed_ids.append(sid)
            progress(f"    FAILED - excluded")
            continue
        filmed[sid] = result
    progress(f"  filmed: {len(filmed)}/{len(filmable)} "
             f"in {time.monotonic() - t0:.1f}s")
    if failed_ids:
        progress(f"  excluded (failed): {failed_ids}")
    if not filmed:
        raise RuntimeError(
            "3D: 全ショットが撮影失敗しました。"
            "Replay APIの状態を確認してください。")

    # ---- Phase 2: Finale promotion ----
    finale_id = shots[-1]["shot_id"]
    if finale_id not in filmed:
        remaining = [s for s in shots
                     if s["shot_id"] in filmed]
        if remaining:
            remaining[-1]["is_finale"] = True
            progress(f"  finale promoted: "
                     f"{remaining[-1]['shot_id']}")

    # ---- Phase 3: Beat re-alignment ----
    remaining_shots = [s for s in shots
                       if s["shot_id"] in filmed]
    beats = music.get("beats") or []
    cursor = 0.0
    for shot in remaining_shots:
        if beats:
            cursor = _snap(cursor, beats,
                           cfg["beat_snap_tolerance"])
        shot["output_start"] = round(cursor, 3)
        shot["output_end"] = round(
            cursor + shot["pre_duration"]
            + shot["post_duration"], 3)
        cursor = shot["output_end"]

    # ---- Phase 4: per-shot filter + speed ramp ----
    with tempfile.TemporaryDirectory(prefix="montage-3d-") as tmp:
        tmp = Path(tmp)
        clips = []
        for i, shot in enumerate(remaining_shots):
            sid = shot["shot_id"]
            info = filmed[sid]
            if info["kind"] == "multiangle":
                angle_cut = _cut_multiangle(
                    info["clips"], shot, cfg, tmp, i)
                filtered = _apply_filter_3d(
                    angle_cut, shot, cfg, tmp, i,
                    is_multiangle=True)
            else:
                filtered = _apply_filter_3d(
                    info["clips"][0], shot, cfg, tmp, i,
                    is_multiangle=False)
            ramped = _apply_speed_ramp(
                filtered, shot.get("speed_ramp") or {},
                cfg, tmp, i)
            dur = _probe_dur(ramped)
            clips.append((ramped, max(0.3, dur)))
            progress(f"  [3D] {sid} "
                     f"{info['kind']} -> {dur:.2f}s")

        video_only = tmp / "video_only.mp4"
        progress("  xfade chain...")
        from .one_click import _xfade_chain
        _xfade_chain(
            clips, video_only,
            cfg.get("xfade_duration", 0.30),
            transition="dip_finale",
            fade_in=cfg["fade_in_seconds"],
            fade_out=cfg["fade_out_seconds"],
            has_audio=False)

        graded = tmp / "graded.mp4"
        progress("  post-xfade grading...")
        from .one_click import _grade_final_video
        _grade_final_video(
            video_only, graded, cfg,
            beat_times=music.get("beats") or [],
            fps=fps, progress=progress)

        # fix127: aud_skill_duck/accent events (same helper
        # as the main path; both render paths execute them).
        from .one_click import _skill_audio_events
        cfg = dict(cfg)
        cfg["ai_skill_audio_events"] = _skill_audio_events(
            remaining_shots)
        final = _mix_bgm_only(
            graded, plan.get("_audio_file"), out_3d, cfg,
            music, progress)
    return final


def _film_one_shot_3d(shot, cfg, progress):
    """Film one shot via Replay API (or use pre-recorded)."""
    from .camera_presets import (
        generate_preset_keys, apply_rate_limits)

    mode = shot.get("_3d_mode", "replay_api")
    source = shot["source_3d"]
    kill_rel = shot["pre_duration"]
    total_dur = shot["pre_duration"] + shot["post_duration"]

    angles = shot.get("ai_multiangle_angles") or []
    is_multi = (shot.get("ai_multiangle")
                and len(angles) >= 2)

    if mode == "prerecorded":
        # 事前録画を使う（multiangleなし）
        if is_multi:
            # 事前録画1本からmultiangleは作れない → singleへ
            is_multi = False
        return {"kind": "single",
                "clips": [source["video"]]}

    # Replay API filming
    from .replay_film import film_shot_safe
    replay = source["replay"]
    ss = source["ss"]
    dur = source["dur"]

    if is_multi:
        clip_list = []
        for angle in angles[:cfg.get(
                "multiangle_max_angles", 3)]:
            try:
                keys = generate_preset_keys(
                    angle, kill_rel=kill_rel,
                    total_dur=total_dur, fps=cfg["fps"],
                    dist_mult=shot.get(
                        "ai_camera_distance_mult"),
                    is_first_shot=False)
                keys = apply_rate_limits(keys)
                clip = film_shot_safe(
                    replay, ss, dur, keys, cfg)
                if clip:
                    clip_list.append((angle, clip))
                    progress(f"    angle {angle}: ok")
                else:
                    progress(f"    angle {angle}: FAILED")
            except Exception as exc:
                progress(f"    angle {angle}: {exc}")
        if len(clip_list) < 2:
            return None
        return {"kind": "multiangle",
                "clips": clip_list}

    preset = shot.get("ai_camera_preset")
    if not preset:
        # fix108: camera preset is an AI decision; no program default.
        raise ValueError(
            f"{shot.get('shot_id')}: ai_camera_presetが無いため"
            "撮影しません（演出判断はAI必須）")
    try:
        keys = generate_preset_keys(
            preset, kill_rel=kill_rel,
            total_dur=total_dur, fps=cfg["fps"],
            dist_mult=shot.get("ai_camera_distance_mult"),
            is_first_shot=False)
        keys = apply_rate_limits(keys)
        clip = film_shot_safe(replay, ss, dur, keys, cfg)
        if clip:
            return {"kind": "single", "clips": [clip]}
        progress(f"    film failed for {shot['shot_id']}")
        return None
    except Exception as exc:
        progress(f"    single failed: {exc}")
        return None


def _cut_multiangle(angle_clips, shot, cfg, tmp_dir, idx):
    w, h = cfg["resolution"]
    fps = cfg["fps"]
    pre = shot["pre_duration"]
    total = pre + shot["post_duration"]
    n = len(angle_clips)
    if n == 2:
        cuts = [(0.0, pre - 0.3), (pre - 0.3, total)]
    elif n == 3:
        cuts = [(0.0, pre * 0.4),
                (pre * 0.4, pre - 0.3),
                (pre - 0.3, total)]
    else:
        step = total / n
        cuts = [(i * step, (i + 1) * step)
                for i in range(n)]
    inputs = []
    for _, clip in angle_clips[:n]:
        inputs += ["-i", clip]
    fc_parts = []
    for i, (s0, s1) in enumerate(cuts):
        fc_parts.append(
            f"[{i}:v]trim=start={s0:.3f}:end={s1:.3f},"
            f"setpts=PTS-STARTPTS,"
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={fps}[a{i}]")
    fade = cfg.get("multiangle_cut_fade_s", 0.10)
    prev = "[a0]"
    cum = cuts[0][1] - cuts[0][0]
    for i in range(1, len(cuts)):
        offset = max(0.0, cum - fade)
        dur_i = cuts[i][1] - cuts[i][0]
        out_lbl = (f"[v{i}]" if i < len(cuts) - 1
                   else "[vout]")
        fc_parts.append(
            f"{prev}[a{i}]xfade=transition=fade:"
            f"duration={fade:.3f}:offset={offset:.3f}"
            f"{out_lbl}")
        prev = out_lbl
        cum = cum + dur_i - fade
    fc = ";".join(fc_parts)
    out_path = tmp_dir / f"multiangle-{idx:03d}.mp4"
    subprocess.run([
        FFMPEG, "-y", "-hide_banner", "-nostats",
        *inputs, "-filter_complex", fc, "-map", "[vout]",
        "-c:v", "libx264", "-crf", "12", "-preset", "medium",
        "-an", str(out_path)],
        check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    return out_path


def _apply_filter_3d(clip_path, shot, cfg, tmp_dir, idx,
                     is_multiangle=False):
    w, h = cfg["resolution"]
    bar = cfg["cinema_bar_fraction"]
    fps = cfg["fps"]
    kill_rel = shot["pre_duration"]
    kf_a = max(0.0, kill_rel - 0.04)
    kf_b = kill_rel + 0.04
    if is_multiangle:
        vf_parts = [
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos",
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
            f"fps={fps}",
            f"eq=brightness='0.45*between(t,{kf_a:.3f},"
            f"{kf_b:.3f})':eval=frame",
            f"drawbox=x=0:y=0:w=iw:h=ih*{bar}:"
            "color=black:t=fill",
            f"drawbox=x=0:y=ih*{1 - bar}:w=iw:h=ih*{bar}:"
            "color=black:t=fill",
        ]
        if cfg.get("vignette"):
            vf_parts.append(f"vignette={cfg['vignette']}")
        vf_parts.append("format=yuv420p")
    else:
        from .one_click import (
            _build_shot_filters, _lut_bench_choice,
            _lut_filter_segment, _select_lut,
            _vulkan_device_args)
        from .one_click import FFMPEG as _OC_FFMPEG
        # fix129: measured GPU libplacebo LUT when the bench
        # picked it (resolved ffmpeg 8.1, not PATH ffmpeg);
        # CPU lut3d segment is the fallback retry below.
        _lut = _select_lut(shot, cfg)
        _lut_gpu = bool(_lut) \
            and _lut_bench_choice()["lut"] == "gpu"
        vf_parts = _build_shot_filters(
            shot, cfg, kill_rel, fps,
            use_gpu_lut=_lut_gpu)
        vf = ",".join(vf_parts)
        out_path = tmp_dir / f"filtered-{idx:03d}.mp4"
        _cmd = [
            _OC_FFMPEG if _lut_gpu else FFMPEG,
            "-y", "-hide_banner", "-nostats",
            *(_vulkan_device_args() if _lut_gpu else []),
            "-i", clip_path, "-vf", vf, "-an",
            "-c:v", "libx264", "-crf", str(cfg["crf"]),
            "-preset", cfg["preset"], str(out_path)]
        try:
            subprocess.run(
                _cmd, check=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            if not _lut_gpu:
                raise
            _vf_cpu = vf.replace(
                _lut_filter_segment(_lut, True),
                _lut_filter_segment(_lut, False))
            _drop = set(_vulkan_device_args())
            _cmd = [c for c in _cmd if c not in _drop]
            _cmd[0] = FFMPEG
            _cmd[_cmd.index("-vf") + 1] = _vf_cpu
            subprocess.run(
                _cmd, check=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
        return out_path
    vf = ",".join(vf_parts)
    out_path = tmp_dir / f"filtered-{idx:03d}.mp4"
    subprocess.run([
        FFMPEG, "-y", "-hide_banner", "-nostats",
        "-i", clip_path, "-vf", vf, "-an",
        "-c:v", "libx264", "-crf", str(cfg["crf"]),
        "-preset", cfg["preset"], str(out_path)],
        check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    return out_path


def _apply_speed_ramp(clip_path, ramp, cfg, tmp_dir, idx):
    from .one_click import _apply_speed_ramp_per_segment
    out_path = tmp_dir / f"ramped-{idx:03d}.mp4"
    _apply_speed_ramp_per_segment(
        clip_path, out_path, ramp, cfg["fps"],
        has_audio=False, target_dur=None)
    return out_path


def _probe_dur(path):
    from .one_click import _probe_video_info
    info = _probe_video_info(path)
    return info["duration"] if info else 0.0


def _mix_bgm_only(video, audio_file, out_mp4, cfg,
                   music, progress=print):
    if not audio_file or not Path(audio_file).is_file():
        # BGMなしでも完了
        import shutil
        shutil.copy(video, out_mp4)
        return str(out_mp4)
    m_start = music["start"]
    m_dur = music["duration"]
    bgm_vol = cfg["bgm_volume"]
    fo_st = max(0.5, m_dur - 1.0)
    from .one_click import _skill_audio_volume_filter
    af = (
        f"atrim=start={m_start:.3f}:duration={m_dur:.3f},"
        f"asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d=0.5,"
        f"afade=t=out:st={fo_st:.3f}:d=1.0,"
        f"{_skill_audio_volume_filter(cfg, bgm_vol)}")
    out_path = Path(out_mp4)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        FFMPEG, "-y", "-hide_banner", "-nostats",
        "-i", str(video), "-i", audio_file,
        "-filter_complex", f"[1:a]{af}[a]",
        "-map", "0:v:0", "-map", "[a]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-shortest", "-movflags", "+faststart",
        str(out_path)],
        check=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    return str(out_path)


def _snap(t, grid, tol):
    if not grid:
        return t
    near = min(grid, key=lambda g: abs(g - t))
    return near if abs(near - t) <= tol else t