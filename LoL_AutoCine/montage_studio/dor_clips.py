"""dor.gg highlight-clip material: assignment, sync and shot sources.

Design: dor-clip-folder-design.md.  The kill list stays TotalEvents;
each DOR clip is footage for the kill(s) it covers.  Measured on PC
(2026-12-11): clip files run about 33.8s while the declared
recOffsetSec..clipEndTime window is about 11.6s, and the file's
savedAt/filename wall time matches clipEndTime (plus the full
recording offset), not offsetSec+duration.  So a long clip file
ENDS at clipEndTime and contains a pre-event buffer before the
declared window: its start is clipEndTime - actual duration, and
the kill sits near the end of the file.  When the real length
matches the declared window, the start comes from ReplayOffsets
``offsetSec`` (precise) or ``recOffsetSec`` with a warning.

Production plans on a virtual match-time timeline (sync identity),
then apply_clip_sources() rewrites each shot to a concrete source
file with file-local source frames: clip footage preferred, the full
recording fills scenes without a clip, scenes with no material are
dropped with a warning (never silently).  Shot ranges are clamped
to the material range protecting the kill moment (1.2s before /
1.4s after) whenever any material can: a clip that cannot protect
the kill falls back to the full recording, and when no material
reaches the full protection window the shot is still kept with a
shortened lead-in/out (the kill moment itself stays in frame)
instead of being dropped (PC 2026-12-12: the 4s lead-in dropped
3 of 4 shots).  Only material that does not contain the kill
moment at all drops the scene.
"""
from __future__ import annotations

import math
from pathlib import Path

from .planner import FPS, PlanError

REPLAY_OFFSETS_NAME = "ReplayOffsets.json"
PROTECT_BEFORE = 1.2
PROTECT_AFTER = 1.4

STATE_MAIN = "clip_main"
STATE_INTERVAL = "clip_interval"
STATE_FULL = "full_recording"
STATE_NONE = "no_material"

_LABELS = {
    STATE_MAIN: "クリップあり",
    STATE_INTERVAL: "クリップあり（同区間）",
    STATE_FULL: "クリップなし（全体録画で補完）",
    STATE_NONE: "クリップなし（この場面は入りません）",
}


def clip_status_label(state):
    return _LABELS.get(state, "")


def validate_dor_filename(filename):
    """A dor.gg JSON entry name must be a plain file name (fix26-12).

    The ClipEvents.json keys become paths inside the match folder,
    so a crafted ``../outside.mp4`` / ``sub/clip.mp4`` / absolute or
    drive-qualified name must never point outside that folder.
    Separators (both kinds, whichever OS), ``..``/``.`` components,
    empty names and control characters are rejected.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise PlanError(
            "dor.gg JSON のファイル名が空です。"
            "同じ試合のフォルダか確認してください")
    if (filename != filename.strip() or filename in (".", "..")
            or "/" in filename or "\\" in filename
            or "\x00" in filename
            or any(ord(ch) < 0x20 for ch in filename)
            or (len(filename) >= 2 and filename[1] == ":")):
        raise PlanError(
            f"dor.gg JSON のファイル名が不正です（{filename}）。"
            "フォルダの外を指す名前は使えません。"
            "同じ試合のフォルダか確認してください")
    return filename


def safe_folder_path(folder, filename):
    """``folder / filename`` proven to stay inside ``folder``.

    The name is validated as a plain file name and the resolved
    path (symlinks followed) must sit directly in the resolved
    folder, so a symlink planted in the folder cannot smuggle
    footage from outside it either.
    """
    validate_dor_filename(filename)
    if folder is None or (isinstance(folder, str) and not folder.strip()):
        raise PlanError("dor.ggフォルダが指定されていません")
    base = Path(folder).expanduser().resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        raise PlanError(
            f"dor.gg JSON のファイルがフォルダの外を指しています"
            f"（{filename}）。同じ試合のフォルダか確認してください")
    return candidate


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def parse_replay_offsets(data):
    """ReplayOffsets.json -> {clip filename: offsetSec}.  Tolerant:
    a malformed file yields {} (caller warns), never a guess."""
    out = {}
    if not isinstance(data, dict):
        return out
    for name, entry in data.items():
        try:
            validate_dor_filename(name)
        except PlanError:
            continue  # tolerant: a traversal name is simply ignored
        if isinstance(entry, dict) \
                and _is_number(entry.get("offsetSec")) \
                and float(entry["offsetSec"]) >= 0:
            out[name] = float(entry["offsetSec"])
    return out


def build_clips(highlights, offsets, folder, durations=None):
    """Highlight entries -> clip dicts with resolved start/basis.

    highlights: (filename, event_type, rec_offset, clip_end,
    event_ids) from dor_flow._parse_clip_events.  durations maps
    filename -> probed seconds (optional; used only to flag a clip
    whose real length disagrees with its declared interval).
    """
    if highlights is None or isinstance(highlights, (str, bytes, dict)):
        raise PlanError("dor.ggクリップ一覧が不正です")
    if offsets is None:
        offsets = {}
    if not isinstance(offsets, dict):
        raise PlanError("dor.ggクリップ位置情報が不正です")
    if durations is not None and not isinstance(durations, dict):
        raise PlanError("dor.ggクリップ長情報が不正です")
    durations = durations or {}
    clips = []
    for entry in highlights:
        if not isinstance(entry, (list, tuple)) or len(entry) != 5:
            raise PlanError("dor.ggクリップ情報が不正です")
        filename, event_type, rec_offset, clip_end, event_ids = entry
        validate_dor_filename(filename)
        if not isinstance(event_type, str) or not event_type.strip():
            raise PlanError("dor.ggクリップの種類が不正です")
        if not _is_number(rec_offset) or not _is_number(clip_end) \
                or rec_offset < 0 or clip_end <= 0 or rec_offset > clip_end:
            raise PlanError("dor.ggクリップの時刻が不正です")
        if event_ids is None or isinstance(event_ids, (str, bytes)):
            raise PlanError("dor.ggクリップのイベント一覧が不正です")
        event_ids = list(event_ids)
        if any(type(i) is not int or i < 0 for i in event_ids):
            raise PlanError("dor.ggクリップのイベントIDが不正です")
        offset = offsets.get(filename)
        if offset is not None and not _is_number(offset):
            offset = None
        if offset is not None and 0 <= offset <= clip_end:
            start, basis = offset, "offsetSec"
        else:
            start, basis = float(rec_offset), "recOffsetSec"
        path = safe_folder_path(folder, filename) if folder else Path(filename)
        duration = durations.get(filename)
        declared_start = float(start)
        if _is_number(duration) and float(duration) > \
                (float(clip_end) - declared_start) + 1.5:
            # Long buffer file ending at clipEndTime (see module
            # docstring): start from the end, not the window start.
            start = float(clip_end) - float(duration)
            basis = "clip_end_minus_duration"
        clips.append({
            "filename": filename,
            "path": str(path),
            "event_type": event_type,
            "rec_offset": float(rec_offset),
            "clip_end": float(clip_end),
            "start_match": float(start),
            "declared_start": declared_start,
            "sync_basis": basis,
            "event_ids": [int(i) for i in event_ids],
            "file_exists": path.is_file(),
            "duration": float(duration) if _is_number(duration) else None,
        })
    return clips


def _clip_covers(clip, kill_time):
    return clip["start_match"] - 0.01 <= kill_time <= clip["clip_end"] + 0.01


def assign_clips(kill_rows, clips, full_available):
    """event_id -> {state, clip(filename|None), reason}.

    EventID match is primary; interval coverage is the fallback
    (main-event clip preferred, then the clip whose centre is
    closest to the kill).  Object clips only count via interval.
    Missing clip files never count as material.
    """
    if kill_rows is None or isinstance(kill_rows, (str, bytes, dict)) \
            or clips is None or isinstance(clips, (str, bytes, dict)):
        raise PlanError("dor.ggクリップ割り当て情報が不正です")
    kill_rows = list(kill_rows)
    clips = list(clips)
    if any(not isinstance(c, dict) for c in clips):
        raise PlanError("dor.ggクリップ情報が不正です")
    for c in clips:
        validate_dor_filename(c.get("filename"))
    usable = [c for c in clips if c.get("file_exists")]
    by_event = {}
    for clip in usable:
        for event_id in clip["event_ids"]:
            by_event.setdefault(event_id, []).append(clip)
    result = {}
    for row in kill_rows:
        if not isinstance(row, dict) or type(row.get("event_id")) is not int \
                or not _is_number(row.get("time")):
            raise PlanError("dor.ggキル情報が不正です")
        event_id, t = row["event_id"], float(row["time"])
        main = [c for c in by_event.get(event_id, [])
                if c["event_type"] != "Object"]
        if main:
            clip = main[0]
            result[event_id] = {"state": STATE_MAIN,
                                "clip": clip["filename"],
                                "reason": "クリップの主イベント"}
            continue
        covering = [c for c in usable if _clip_covers(c, t)]
        if covering:
            clip = min(covering, key=lambda c: abs(
                (c["start_match"] + c["clip_end"]) / 2 - t))
            result[event_id] = {"state": STATE_INTERVAL,
                                "clip": clip["filename"],
                                "reason": "別クリップの区間内に写っています"}
            continue
        if full_available:
            result[event_id] = {"state": STATE_FULL, "clip": None,
                                "reason": "全体録画から切り出します"}
        else:
            result[event_id] = {"state": STATE_NONE, "clip": None,
                                "reason": "クリップも全体録画もありません"}
    return result


def _material_candidates(shot, clips_by_name, assignments, full):
    """All usable materials for a shot, best-first preference order.

    Returns [(kind, clip_or_None, match_lo, match_hi, basis), ...]:
    the anchor event's assigned clip, then any other existing clip,
    then the full recording.  Coverage/protection is judged by the
    caller, so a short assigned clip no longer hides a full
    recording that could protect the kill (PC 2026-12-12).
    """
    anchor_id = int(shot["anchor_event"])
    assigned = assignments.get(anchor_id, {})
    ordered = []
    if assigned.get("clip") in clips_by_name:
        ordered.append(clips_by_name[assigned["clip"]])
    for clip in clips_by_name.values():
        if clip not in ordered:
            ordered.append(clip)
    candidates = []
    for clip in ordered:
        if clip.get("file_exists"):
            candidates.append(("clip", clip, clip["start_match"],
                               clip["clip_end"], clip["sync_basis"]))
    if full and _is_number(full.get("match_lo")) \
            and _is_number(full.get("match_hi")) \
            and float(full["match_hi"]) > float(full["match_lo"]):
        candidates.append(("full", None, float(full["match_lo"]),
                           float(full["match_hi"]), "full_recording"))
    return candidates


def _choose_material(shot, clips_by_name, assignments, full):
    """Pick material + clamped range for a shot, or None to drop.

    Returns (kind, clip, match_lo, match_hi, basis, lo, hi,
    protects).  The planned shot window is clamped to the
    material.  "Protects" means the material does not cut into
    the protection window (1.2s before the first event / 1.4s
    after the last) beyond what the plan itself already cuts:
    since the post-kill tail became 1.0s (Aimin 2026-12-12), an
    uncapped 1.4s requirement failed every normal shot and
    dropped 3 of 4 on PC.  Preference: material that protects
    (clip before full recording); otherwise the material keeping
    the most protection on the weaker side, so the shot survives
    with a shortened lead-in instead of dropping.  Material that
    does not contain every event moment is unusable.
    """
    start_m = shot["source_start"] / FPS
    end_m = shot["source_end"] / FPS
    first_t = min(e["match_time"] for e in shot["events"])
    last_t = max(e["match_time"] for e in shot["events"])
    need_before = min(PROTECT_BEFORE, max(0.0, first_t - start_m))
    need_after = min(PROTECT_AFTER, max(0.0, end_m - last_t))
    best = None
    for priority, (kind, clip, match_lo, match_hi, basis) in enumerate(
            _material_candidates(shot, clips_by_name, assignments, full)):
        lo = max(start_m, match_lo)
        hi = min(end_m, match_hi)
        if lo > first_t or hi < last_t or hi - lo < 0.5:
            continue  # kill moment itself is not in this material
        protects = lo <= first_t - need_before + 1e-9 \
            and hi >= last_t + need_after - 1e-9
        # Weaker-side protection ratio decides among unprotected
        # candidates; preference order breaks ties (clip first).
        ratio = min((first_t - lo) / need_before if need_before else 1.0,
                    (hi - last_t) / need_after if need_after else 1.0)
        key = (0 if protects else 1, -ratio if not protects else 0.0,
               priority)
        if best is None or key < best[0]:
            best = (key, kind, clip, match_lo, match_hi, basis,
                    lo, hi, protects)
    if best is None:
        return None
    return best[1:]


def apply_clip_sources(plan, spec):
    """Rewrite plan shots to concrete multi-source footage in place.

    spec: {"clips": [...build_clips dicts...],
           "full": {"path","offset","match_lo","match_hi"} | None,
           "assignments": {event_id: {...}} (str keys ok)}
    Shots are planned on the virtual match-time timeline
    (source frames == match frames).  Returns dropped shot ids.
    Output timeline is rebuilt gapless; beat_frames become the
    surviving anchor beats (clamping/dropping can shift anchors off
    the original beats -- recorded as a warning, never hidden).
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("shots"), list) \
            or not plan["shots"]:
        raise PlanError("クリップを割り当てる計画が不正です")
    if not isinstance(spec, dict):
        raise PlanError("dor.ggクリップ情報が不正です。フォルダを読み込み直してください")
    clips = spec.get("clips") or []
    if not isinstance(clips, list) or not clips \
            or any(not isinstance(c, dict) for c in clips):
        raise PlanError("dor.ggクリップ情報が不正です。フォルダを読み込み直してください")
    folder = spec.get("folder")
    for clip in clips:
        validate_dor_filename(clip.get("filename"))
        if folder:
            # The spec may come from a saved project: the clip path
            # must still resolve inside the dor folder (fix26-12).
            expected = safe_folder_path(folder, clip["filename"])
            raw_path = clip.get("path")
            if raw_path and Path(raw_path).expanduser().resolve() != expected:
                raise PlanError(
                    "dor.ggクリップがフォルダの外を指しています"
                    f"（{clip['filename']}）。"
                    "フォルダを読み込み直してください")
            clip["path"] = str(expected)
        for key in ("start_match", "clip_end"):
            if not _is_number(clip.get(key)):
                raise PlanError("dor.ggクリップの時刻が不正です")
    clips_by_name = {c["filename"]: c for c in clips}
    assignments = {}
    for key, value in (spec.get("assignments") or {}).items():
        try:
            assignments[int(key)] = value
        except (TypeError, ValueError):
            continue
    full = spec.get("full")
    if full is not None and not isinstance(full, dict):
        raise PlanError("dor.gg全体録画の情報が不正です")
    if folder and full and full.get("path"):
        base = Path(folder).expanduser().resolve()
        if Path(full["path"]).expanduser().resolve().parent != base:
            raise PlanError(
                "dor.gg全体録画がフォルダの外を指しています。"
                "フォルダを読み込み直してください")
    warnings = plan.setdefault("warnings", [])
    kept, dropped = [], []
    cursor = 0
    for shot in plan["shots"]:
        material = _choose_material(shot, clips_by_name, assignments,
                                    full)
        if material is None:
            dropped.append(shot["shot_id"])
            warnings.append(
                f"{shot['shot_id']} はキル場面を含む素材がないため"
                "入りません")
            continue
        (kind, clip, match_lo, match_hi, basis,
         lo, hi, protects) = material
        # Virtual source range in match seconds.
        start_m = shot["source_start"] / FPS
        end_m = shot["source_end"] / FPS
        first_t = min(e["match_time"] for e in shot["events"])
        last_t = max(e["match_time"] for e in shot["events"])
        if not protects:
            # No material reaches the full protection window: keep
            # the shot with a shortened lead-in/out (kill moment
            # itself is in frame) instead of dropping it.
            warnings.append(
                f"{shot['shot_id']} は素材が短いためキル前"
                f"{first_t - lo:.1f}秒／キル後{hi - last_t:.1f}秒に"
                "短くして残しました")
        elif lo > start_m or hi < end_m:
            warnings.append(
                f"{shot['shot_id']} はクリップの範囲に合わせて"
                f"{end_m - start_m:.1f}秒から{hi - lo:.1f}秒に"
                "切り詰めました")
        # File-local frames: clip files start at start_match; the
        # full recording starts at match time -offset.
        origin = clip["start_match"] if kind == "clip" else -full["offset"]
        local_start = int(round((lo - origin) * FPS))
        local_end = int(round((hi - origin) * FPS))
        if local_start < 0:
            local_end -= local_start
            local_start = 0
        length = local_end - local_start
        if length < 1:
            dropped.append(shot["shot_id"])
            continue
        shot = dict(shot)
        shot["source_start"] = local_start
        shot["source_end"] = local_end
        shot["output_start"] = cursor
        shot["output_end"] = cursor + length
        events = []
        for e in shot["events"]:
            e = dict(e)
            e["source_frame"] = int(round((e["match_time"] - origin) * FPS))
            e["output_frame"] = cursor + e["source_frame"] - local_start
            events.append(e)
        shot["events"] = events
        anchor = next(e for e in events
                      if e["id"] == shot["anchor_event"])
        shot["anchor_output"] = anchor["output_frame"]
        camera = shot.get("camera")
        if isinstance(camera, dict):
            camera = dict(camera)
            # The capture bridge derives the shot window from the
            # first event and its file-local frame, so the camera
            # window must use that same frame-quantised derivation.
            # Writing the unquantised material bounds (lo/hi) here
            # disagreed by up to a frame and held every clip shot
            # ("camera and timeline disagree", PC 2026-12-11).
            ev0 = events[0]
            cap_start = ev0["match_time"] - \
                (ev0["source_frame"] - local_start) / FPS
            cap_end = cap_start + length / FPS
            camera["first_event_match_time"] = ev0["match_time"]
            camera["capture_start_match_time"] = round(cap_start, 5)
            camera["capture_end_match_time"] = round(cap_end, 5)
            lo_t = cap_start - first_t
            hi_t = cap_end - first_t
            keys = []
            for k in camera.get("scene_keyframes", []):
                k = dict(k)
                k["time"] = round(min(max(k.get("time", 0), lo_t),
                                      hi_t), 5)
                if keys and k["time"] - keys[-1]["time"] < 0.04:
                    continue
                keys.append(k)
            if len(keys) < 2:
                keys = [{"time": round(lo_t, 5), "yaw": 0.0,
                         "zoom": 0.0, "fov": 0.0},
                        {"time": round(hi_t, 5), "yaw": 0.0,
                         "zoom": 0.0, "fov": 0.0}]
            camera["scene_keyframes"] = keys
            shot["camera"] = camera
        shot["source_file"] = clip["path"] if kind == "clip" \
            else full["path"]
        shot["source_kind"] = kind
        shot["source_clip"] = clip["filename"] if kind == "clip" else None
        shot["sync_basis"] = basis
        cursor += length
        kept.append(shot)
    if not kept:
        raise PlanError(
            "クリップのある場面が残りませんでした。"
            "全体録画のあるフォルダか、別の対象を選んでください")
    for i, shot in enumerate(kept):
        shot["shot_id"] = f"shot-{i + 1:03d}"
    plan["shots"] = kept
    plan["duration_frames"] = cursor
    plan["beat_frames"] = sorted({s["anchor_output"] for s in kept})
    if dropped:
        plan.setdefault("omitted_event_ids", [])
        warnings.append(
            f"素材のない場面{len(dropped)}件は入りませんでした")
    plan["dor_clips"] = {
        "schema": "AC_MONTAGE_DOR_CLIPS_V1",
        "clip_shots": sum(1 for s in kept if s["source_kind"] == "clip"),
        "full_shots": sum(1 for s in kept if s["source_kind"] == "full"),
        "dropped_shots": dropped,
        "sync_bases": sorted({s["sync_basis"] for s in kept}),
    }
    return dropped
