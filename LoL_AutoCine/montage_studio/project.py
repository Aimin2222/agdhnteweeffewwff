"""Project registration and single-run orchestration for recording preview."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, replace

from . import media, music_cache
from .capture_bridge import draft_handoff
from .climax import (
    ClimaxResult, align_target, choose_music_section, climax_to_dict,
    detect_climax, estimate_want_seconds,
)
from .manual_edit import load_manual_file
from .manual_events import ManualEventError, merge_events
from .auto_judgment import build_auto_judgment
from .reference import analyze_reference
from .music import MusicAnalysis, energy_curve, supplied_beats
from .optional_tools import (analyze_beat_this, measure_scene_motion,
                             optional_config, optional_report)
from .dor_clips import apply_clip_sources
from .planner import (FPS, Preferences, Sync, adapt_preferences_for_short_music,
                      duration_mismatch, impacts, make_plan, norm, number,
                      PlanError)

VIDEO={".mp4",".mov",".mkv",".avi",".webm"}
AUDIO={".wav",".mp3",".flac",".m4a",".aac",".ogg",".opus",".mp4"}

# Output orientation (Shorts, design section 4.2). "horizontal" is
# the existing 1920x1080 output; "vertical" is 1080x1920 only;
# "both" renders both files. The default (key absent) is horizontal,
# so old projects and old callers keep the current output.
OUTPUT_MODES=("horizontal","vertical","both")


def output_mode_of(project):
    """Validated output_mode for a project dict. Unknown values fail
    loudly instead of silently rendering the wrong orientation."""
    if not isinstance(project,dict):
        raise PlanError("制作情報が不正です")
    mode=project.get("output_mode","horizontal")
    if mode not in OUTPUT_MODES:
        raise PlanError("出力モードが不正です（horizontal / vertical / both）")
    return mode
MAX_JSON=2*1024*1024


def load_json(p):
    p=media.local_file(p,{".json"})
    if p.stat().st_size>MAX_JSON:raise PlanError("JSON too large")
    return json.loads(p.read_text(encoding="utf-8-sig"))


def scan_rows(value):
    # Core scanner ScanResult.events is normalized. Also accept its original
    # Riot ChampionKill event shape; no API connection or replay inference.
    if isinstance(value,dict):
        if "complete" in value and value["complete"] is not True:
            raise PlanError("scanner export incomplete; rescan before planning")
        value=value.get("events") if "events" in value else value.get("Events")
    if not isinstance(value,list) or not 1<=len(value)<=10000:
        raise PlanError("event JSON needs a nonempty scanner events array")
    rows=[]
    for row in value:
        if not isinstance(row,dict):raise PlanError("invalid event record")
        if "EventName" in row:
            if row["EventName"]!="ChampionKill":continue
            row={"event_id":row.get("EventID"),"time":row.get("EventTime"),
                 "killer":row.get("KillerName"),"victim":row.get("VictimName"),
                 "assisters":row.get("Assisters",[])}
        rows.append(row)
    return rows


def _merge_manual_events(project, events):
    """Merge the registered manual-events file into the scanner events.

    Step 5 integration point (killtime-step1-design-muse.md section 5):
    called from prepare() right after scan_rows(...) and right before
    impacts(...). The manual-events JSON file is an INPUT
    (project["manual_events_json"], set by Studio.start() when manual
    events exist); scanner output (events_json) is never rewritten and
    the scanner list/dicts are never mutated (merge_events copies).

    Returns (merged_events, manual_rows): merged is the time-ordered list
    for impacts(); manual_rows is the list of merged manual rows
    (source "manual"/"manual_edit") for the post-impacts outcome check
    (_manual_outcome). When manual_events_json is absent or empty,
    returns (events, []) and planning proceeds exactly as before.

    Missing/corrupt file: raises PlanError (fail loudly). The file is
    registered only when the user has manual events, so a file that
    cannot be read means the user's manual kills would silently vanish
    from the plan. This matches step 3 (save failure aborts production)
    and step 4 (load failure blocks the GUI operation): never produce a
    plan that silently drops what the user entered. The notes field of
    the file is loaded by load_manual_file but never passed to the
    merge -- notes are for GUI display only and never reach the planner.

    Merge rejections (duplicate time against a scanner event, unknown
    edit target, stale edit) also raise PlanError with the reason.
    Out-of-range manual events are NOT rejected here: they are warned
    about in _manual_outcome and left for impacts() to drop, so one
    stale entry (e.g. after re-anchoring between sessions) never blocks
    the whole production.
    """
    manual_path = project.get("manual_events_json")
    if not manual_path:
        return events, []
    if not isinstance(manual_path, str):
        raise PlanError("manual_events_json must be a file path string")
    try:
        entries, _notes = load_manual_file(manual_path)
    except (OSError, ValueError) as exc:
        raise PlanError(
            "手動イベントファイルが読めません："
            f"{manual_path} ({exc})。"
            "手動キルが計画から消えるのを防ぐため、制作を中止します。"
            "ファイルを修復するか、manual_events_jsonを外してください") from exc
    if not entries:
        return events, []
    try:
        merged = merge_events(events, entries)
    except ManualEventError as exc:
        raise PlanError(f"手動イベントの統合に失敗しました：{exc}") from exc
    manual_rows = [r for r in merged
                   if r.get("source") in ("manual", "manual_edit")]
    return merged, manual_rows


def _manual_outcome(manual_rows, selected, aliases, sync, progress):
    """Check which merged manual events made it into the plan.

    Called from prepare() right after impacts(...). selected is the list
    of Impact objects (event_id is a string there). Returns
    (applied, dropped): applied is the list of manual event_ids (int)
    present in the plan; dropped is a list of
    {"event_id": int, "time": float, "reason": str} for manual events
    that were merged but dropped by impacts(). Every dropped manual
    event is warned about through progress() with a clear reason, so it
    never vanishes silently:

    * "outside_sync_anchors" -- time outside [match0, match1]; impacts
      drops it without a word, so the warning names the anchor range.
    * "no_matching_alias" -- killer/victim/assisters match no
      player_aliases, so impacts() assigns no role and skips it.
    * "dropped_by_planner" -- a role matched, but the event was dropped
      anyway (same killer/victim pair within 1.5s, or a duplicate id).

    The caller records both lists in the plan, so the outcome is visible
    in the manifest, not only in the transient progress log.
    """
    names = {norm(a) for a in aliases if norm(a)}
    selected_ids = {e.event_id for e in selected}
    applied = []
    dropped = []
    for row in manual_rows:
        event_id = row.get("event_id")
        t = row.get("time")
        if str(event_id) in selected_ids:
            applied.append(event_id)
            continue
        if isinstance(t, (int, float)) \
                and not (sync.match0 <= t <= sync.match1):
            reason = "outside_sync_anchors"
            detail = (f"同期アンカー[{sync.match0}, {sync.match1}]"
                      "の範囲外です")
        else:
            killer = norm(row.get("killer"))
            victim = norm(row.get("victim"))
            assists = row.get("assisters", [])
            role = ("kill" if killer in names else "death" if victim in names
                    else "assist" if isinstance(assists, list)
                    and names.intersection(norm(a) for a in assists)
                    else "")
            if not role:
                reason = "no_matching_alias"
                detail = ("対象プレイヤー（player_aliases）と一致する"
                          "キラー／ビクティム／アシストがありません")
            else:
                reason = "dropped_by_planner"
                detail = ("同じキラー／ビクティムの組み合わせが1.5秒以内に"
                          "重なったか、イベントIDが重複しています")
        dropped.append({"event_id": event_id, "time": t, "reason": reason})
        progress(
            "警告：手動イベント（試合時刻"
            f"{t}秒、event_id {event_id}）は計画に入りませんでした。"
            f"{detail}。一覧で修正するか、削除してください")
    return applied, dropped


def recording_only_sync(duration):
    """Identity Sync for recording-only mode: video time IS match time.

    The sync end is the frame-quantized recording length (vf/FPS, not
    the raw float duration): the planner works in frames, and the
    anchor-range check requires video1 <= vf/FPS. It differs from the
    raw duration by less than one frame (1/60s); to_video/to_match stay
    exact identity. A recording under 5 seconds cannot form a Sync
    (two anchors at least 5 seconds apart, same as manual anchors).
    """
    duration = number(duration, "recording duration")
    vf = int(duration * FPS + 1e-6)
    if vf < 5 * FPS:
        raise PlanError("録画のみモードには5秒以上の録画が必要です")
    end = vf / FPS
    return Sync(0, 0, end, end)


def replay_only_sync(length):
    """Identity Sync for replay-only mode: match time IS the timeline.

    The sync end is the frame-quantized replay length (vf/FPS, not the
    raw float length): the planner works in frames, and the anchor-range
    check requires video1 <= vf/FPS. It differs from the raw length by
    less than one frame (1/60s); to_video/to_match stay exact identity.
    A replay under 5 seconds cannot form a Sync (two anchors at least
    5 seconds apart, same as manual anchors).
    """
    length = number(length, "replay length")
    vf = int(length * FPS + 1e-6)
    if vf < 5 * FPS:
        raise PlanError("リプレイモードには5秒以上のリプレイが必要です")
    end = vf / FPS
    return Sync(0, 0, end, end)


def _replay_length(events_data):
    """Replay length (seconds) from a scanner export dict.

    Replay-only mode needs the replay length to build the identity sync
    and the total frame count. The length lives in the export dict
    ("length", written by collect_event_export). A bare event list
    carries no length, so it cannot drive replay-only mode.
    """
    if isinstance(events_data, dict):
        length = events_data.get("length")
        if length is not None:
            return number(length, "replay length")
    raise PlanError("リプレイモードではイベント出力にリプレイ長（length）が必要です。"
                    "スキャンし直すか、length を含むイベントJSONを使ってください")


def _detect_climax(music, ffmpeg, sec, start, analysis, method):
    """Detect the climax/drop on the selected music section.

    Advisory only: detection never stops prepare(). The energy curve
    comes from the beat analysis itself (HEURISTIC path); in the
    SUPPLIED-beats path the analysis energy is a placeholder (0.5),
    so the music is decoded once more for the curve. A decode failure
    there yields ENERGY_UNAVAILABLE and prepare() continues without
    climax alignment. Returns (ClimaxResult, energy list | None).
    """
    if method == "SUPPLIED":
        try:
            decoded = media.decode_music(music, ffmpeg, sec, start)
            energy = list(decoded.energy)
        except Exception:
            return ClimaxResult(
                method="ENERGY_UNAVAILABLE",
                reason="楽曲のエネルギー曲線を取得できませんでした（ビート指定モード）"), None
    else:
        energy = list(analysis.energy)
    return detect_climax(energy), energy


def _climax_frame(result, project, sec):
    """Output frame of the drop to align the finale to, or None.

    Manual override (project["climax_override"], seconds from the
    selected section start) wins over detection. Alignment is off
    when project["climax_align"] is False. Falls back to the climax
    start when no drop was found (align_target). None means
    make_plan() keeps exactly its old behaviour.
    """
    if project.get("climax_align") is False:
        return None
    override = project.get("climax_override")
    if override is not None:
        t = number(override, "climax override")
        if not 0 <= t < sec:
            raise PlanError("クライマックス時刻は選択区間の範囲内で入力してください")
        return int(round(t * FPS))
    target = align_target(result)
    if target is None:
        return None
    return int(round(target * FPS))


def _mmss(t):
    """Seconds as M:SS for the section-selection reason text."""
    t = max(0.0, float(t))
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _clamp_music_section(start, sec, file_seconds):
    """Clamp a music section into the file (fix39).

    Returns (start, sec, clamped). A stale preset section outside
    a shorter song is pulled back into range instead of stopping
    production; a song under 4s is used whole.
    """
    file_seconds=max(0.0,float(file_seconds))
    floor=min(4.0,file_seconds)
    clamped_start=min(max(float(start),0.0),
                      max(0.0,file_seconds-floor))
    clamped_sec=min(max(float(sec),floor),
                    min(900.0,file_seconds-clamped_start))
    return clamped_start, clamped_sec, (
        clamped_start!=float(start) or clamped_sec!=float(sec))


def _select_music_section(project, selected, prefs, music, music_info, ffmpeg, progress):
    """Choose the music section: auto (from the whole-file climax) or manual.

    Returns (start, sec, section_result). Called from prepare() after
    prefs are final (the reference block may rescale pre/post, which
    the want estimate uses) and just before the manual music_start /
    music_duration are read. Auto-selection is advisory: any detection
    failure falls back to the manual section and prepare() continues;
    only a manual section that is itself invalid (outside the file or
    under 4s) is rejected by the existing validation after this
    function returns.
    """
    file_duration = media.duration(music_info, "audio")
    manual_start = number(project.get("music_start", 0.), "music_start")
    manual_available = file_duration - manual_start
    manual_sec = number(project.get("music_duration", min(manual_available, 900)), "music_duration")

    def _manual(reason):
        return manual_start, manual_sec, {
            "mode": "MANUAL", "start": manual_start,
            "duration": manual_sec, "reason": reason}

    def _auto_fallback(reason, climax_dict, want):
        return manual_start, manual_sec, {
            "mode": "AUTO", "start": manual_start, "duration": manual_sec,
            "want_seconds": want, "climax": climax_dict,
            "reason": reason, "fallback": True}

    if not project.get("music_section_auto"):
        return _manual("楽曲の区間は手動で指定しています")
    if "beats" in project:
        return _manual("ビートマップ指定時は自動選択できません。手動の区間を使います")
    if not selected:
        return _manual("イベントが無いため、自動選択しませんでした。手動の区間を使います")
    # Wanted length: the "music limit" field wins when set (the user's
    # length wish); otherwise estimate it from the kill range. A limit
    # under 4s is invalid, so fall back to manual and let the existing
    # validation reject it exactly as it would a manual 3s section.
    limit = project.get("music_duration")
    if limit is not None:
        want = number(limit, "music_duration")
        if want < 4:
            return _manual("楽曲上限が4秒未満のため、自動選択できません。手動の区間を使います")
        want = max(4.0, min(want, 900.0, file_duration))
    else:
        try:
            want = estimate_want_seconds(selected, prefs, file_duration)
        except PlanError:
            return _manual("イベントが無いため、自動選択しませんでした。手動の区間を使います")
    # Whole-file energy (up to 900s), decoded on its own path so a low
    # beat confidence never blocks it. Any failure here falls back to
    # the manual section; prepare() continues.
    progress("楽曲の区間を自動で選択中")
    try:
        seconds = min(file_duration, 900.0)
        # fix78: the whole-file energy decode is cached per file
        # version; re-runs with the same song skip it.
        cached = music_cache.cache_get(
            music, "whole_file_energy", {"seconds": round(seconds, 3)})
        if cached and isinstance(cached.get("energy"), list) \
                and cached["energy"]:
            energy = tuple(float(v) for v in cached["energy"])
            progress("楽曲の音量変化は前回の解析結果を使います")
        else:
            energy = energy_curve(
                media.decode_pcm(music, ffmpeg, seconds, 0.0))
            music_cache.cache_put(
                music, "whole_file_energy",
                {"seconds": round(seconds, 3)},
                {"energy": [round(float(v), 4) for v in energy]})
        result = detect_climax(energy)
    except Exception:
        reason = "楽曲の音量変化を読み取れませんでした。手動の区間を使います"
        progress(reason)
        return _auto_fallback(reason, asdict(ClimaxResult(
            method="ENERGY_UNAVAILABLE",
            reason="楽曲のエネルギー曲線を取得できませんでした")), want)
    # Manual climax override (section 06): when auto-selection is on,
    # the override is read as seconds from the FILE start (there is no
    # selected section yet for it to be relative to) and used as the
    # drop for the section choice. The method is upgraded too, so a
    # user-asserted drop is honoured even when detection found no
    # clear climax.
    overridden = project.get("climax_override") is not None
    if overridden:
        try:
            t = float(project["climax_override"])
        except (TypeError, ValueError):
            raise PlanError("クライマックス時刻は秒数で入力してください")
        if not 0 <= t < file_duration:
            raise PlanError("クライマックス時刻は楽曲の範囲内で入力してください")
        result = replace(result, method="ENERGY_RISE_PLATEAU", drop_time=t)
    # fix63: pass the whole-file energy curve so the
    # no-clear-climax fallback picks the highest-energy
    # window instead of always the (often quiet) head of
    # the song.  energy_curve() bins are 0.5s, matching
    # choose_music_section's default energy_step.
    start, sec = choose_music_section(
        file_duration, result, want, energy=energy)
    fallback = result.method != "ENERGY_RISE_PLATEAU"
    if fallback:
        # The reason names the section actually chosen: the
        # head only when the loudest window really is there
        # (e.g. a flat song ties to the earliest window).
        section_text = (
            "先頭からの区間" if start <= 0.01 else
            f"一番音量の高い区間（楽曲 {_mmss(start)}〜"
            f"{_mmss(start + sec)}）")
        if result.method == "TOO_SHORT":
            reason = f"楽曲が短いため、{section_text}を使いました"
        else:
            reason = ("はっきりした盛り上がりが見つからなかった"
                      f"ため、{section_text}を使いました")
    else:
        target = result.drop_time if result.drop_time is not None else result.climax_start
        reason = (f"楽曲 {_mmss(start)}〜{_mmss(start + sec)}"
                  f"（ドロップ {_mmss(target)} を含む区間）")
        if overridden:
            reason += "（手動で指定したクライマックス時刻を使用）"
    if file_duration > 900:
        reason += "（楽曲の先頭900秒までしか分析していません）"
    if fallback:
        progress(reason)
    return start, sec, {
        "mode": "AUTO", "start": start, "duration": sec,
        "want_seconds": want, "climax": asdict(result),
        "reason": reason, "fallback": fallback,
        # True when the section was chosen around the manual override:
        # prepare() must not apply the same override again as a
        # section-relative time for the finale (it is file-absolute).
        "override_used": overridden}


def prepare(project,ffmpeg=None,ffprobe=None,progress=lambda s:None,exclude_event_ids=None):
    """Build the montage plan for one production run.

    exclude_event_ids (optional): event ids (int or str) the user
    unchecked in the kill list. They are passed to impacts() and
    never enter the plan. The scanner export file itself is NOT
    filtered (the filming identity check needs the full match set).
    When the exclusion leaves no kill for the plan, prepare() fails
    loudly with a clear message instead of building an empty plan.
    """
    if not isinstance(project,dict) or not project \
            or project.get("schema")!="AC_MONTAGE_PROJECT_V1":
        raise PlanError("unsupported project schema")
    if not project.get("music") or (isinstance(project.get("music"),str)
                                    and not project["music"].strip()):
        raise PlanError("楽曲ファイルが指定されていません")
    if exclude_event_ids is not None and isinstance(
            exclude_event_ids,(str,bytes,dict)):
        raise PlanError("除外イベントID一覧が不正です")
    if "preferences" in project and not isinstance(
            project["preferences"],dict):
        raise PlanError("制作設定（preferences）が不正です")
    if "beats" in project and (not isinstance(project["beats"],(list,tuple))
                               or not project["beats"]):
        raise PlanError("ビート一覧が空です")
    if "sync" in project and not isinstance(project["sync"],dict):
        raise PlanError("同期情報（sync）が不正です")
    input_mode=project.get("input_mode","both")
    if input_mode not in ("both","recording_only","replay_only"):
        raise PlanError("input_mode must be 'both', 'recording_only' or 'replay_only'")
    replay_only=input_mode=="replay_only"
    recording_only=input_mode=="recording_only"
    # CPU encoder policy never NVENC-probes (fix36-E wiring);
    # auto/nvenc keep candidate selection in tools().
    ffmpeg,ffprobe=media.tools(
        ffmpeg,ffprobe,
        prefer_nvenc=project.get("encoder_policy","auto")!="cpu")
    music=media.local_file(project["music"],AUDIO)
    # ROFL is registered only. A local reference is analyzed separately below.
    # Recording-only has no replay: a registered value is ignored (the
    # GUI disables the replay field in this mode), never validated.
    # Replay-only has no recording: the ROFL is required (it is the only
    # source of footage, via 3D filming).
    replay=project.get("replay")
    if replay_only:
        if not replay:
            raise PlanError("リプレイモードではリプレイ（ROFL）が必要です")
        media.local_file(replay,{".rofl"})
    elif replay and not recording_only:
        media.local_file(replay,{".rofl"})
    reference=project.get("reference","")
    if not isinstance(reference,str):raise PlanError("invalid reference metadata")
    music_info=media.probe(music,ffprobe)
    if replay_only:
        # No recording to probe. Events and the replay length come from
        # the scanner export; the sync is the identity sync (match time
        # IS the timeline). A sync specification alongside this mode is
        # a contradiction, rejected early instead of silently ignored
        # (same rule as recording-only).
        if any(k in project for k in ("sync","clock_ocr","auto_sync")):
            raise PlanError("リプレイモードでは同期の指定（sync / clock_ocr / auto_sync）は不要です。指定を外してください")
        if not project.get("events_json"):
            raise PlanError("リプレイモードではスキャンイベント（events_json）が必要です。"
                            "イベントJSONを登録するか、撮影スキャンで取得してください")
        events_data=load_json(project["events_json"])
        length=_replay_length(events_data)
        sync=replay_only_sync(length)
        sync_report={"method":"REPLAY_ONLY_IDENTITY","status":"MATCH_TIME_IS_TIMELINE"}
        events=scan_rows(events_data)
        vf=int(length*FPS+1e-6)
        video=None
    elif project.get("dor_clips"):
        # Clip-folder mode (dor-clip-folder-design.md): plan on the
        # virtual match-time timeline; apply_clip_sources() below
        # rewrites each shot to its clip / full-recording footage.
        spec=project["dor_clips"]
        if not isinstance(spec,dict) or not spec.get("clips"):
            raise PlanError("dor.ggクリップ情報が不正です。フォルダを読み込み直してください")
        game_length=number(spec.get("game_length"),"game length") \
            if spec.get("game_length") is not None else 0
        if game_length<5:
            raise PlanError("試合長が分かりません。dor.ggフォルダを読み込み直してください")
        if not project.get("recording"):
            raise PlanError("録画ファイルが指定されていません")
        video=media.local_file(project["recording"],VIDEO)
        sync=Sync(match0=0.0,video0=0.0,match1=game_length,video1=game_length)
        combined=project.get("sync_method")=="COMBINED_DOR_JSON"
        sync_report={"method":"COMBINED_DOR_CLIPS" if combined else "DOR_CLIPS",
                     "status":"CLIP_OFFSET_SEC" if any(
                         c.get("sync_basis")=="offsetSec"
                         for c in spec["clips"]) else "CLIP_REC_OFFSET_SEC",
                     "match_identity":(
                         "SAME_MATCH_VERIFIED_BEFORE_PRODUCTION"
                         if combined else
                         "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED")}
        events=scan_rows(load_json(project["events_json"]))
        vf=int(game_length*FPS+1e-6)
    else:
        if not project.get("recording"):
            raise PlanError("録画ファイルが指定されていません")
        video=media.local_file(project["recording"],VIDEO)
        source_info=media.probe(video,ffprobe)
        media.stream(source_info,"audio")  # never silently discard game audio
        duration=media.duration(source_info,"video")
        vf=int(duration*FPS+1e-6)
        if recording_only:
            # No sync is needed or allowed: the identity sync makes video
            # time and match time the same. A sync specification alongside
            # this mode is a contradiction, rejected early instead of
            # silently ignored.
            if any(k in project for k in ("sync","clock_ocr","auto_sync")):
                raise PlanError("録画のみモードでは同期の指定（sync / clock_ocr / auto_sync）は不要です。指定を外してください")
            sync=recording_only_sync(duration)
            sync_report={"method":"RECORDING_ONLY_IDENTITY","status":"VIDEO_TIME_IS_MATCH_TIME"}
            events=[]
        else:
            sync_keys=[k for k in ("sync","clock_ocr","auto_sync") if k in project]
            if len(sync_keys)!=1:
                raise PlanError("choose exactly one of manual sync, local clock OCR or auto sync")
            if "clock_ocr" in project:
                from .sync_ocr import read_clock_sync
                sync,sync_report=read_clock_sync(video,source_info,project["clock_ocr"],ffmpeg,progress)
            elif "auto_sync" in project:
                if project["auto_sync"] is not True:
                    raise PlanError("auto_sync must be true")
                from .sync_ocr import read_clock_sync_auto
                try:
                    sync,sync_report=read_clock_sync_auto(
                        video,source_info,{"continuous_same_match":True},ffmpeg,progress)
                except PlanError as exc:
                    # Never fall back to a guessed sync: a wrong sync shifts
                    # every kill, which is worse than no sync at all. The user
                    # switches to manual anchors instead.
                    raise PlanError(f"自動同期に失敗しました：{exc}。手動アンカー（試合の時刻と録画の時刻の対応）を入力してください") from exc
            else:
                sync=Sync(**project["sync"])
                # The GUI may pre-detect the sync and pass it as manual anchors;
                # sync_method records that honestly instead of MANUAL_TWO_ANCHORS.
                # DOR_JSON anchors come from the dor.gg recording JSON offset
                # (dor_flow.compute_sync); the offset is recorded too, and the
                # match identity stays owner-confirmed, not verified.
                method=project.get("sync_method") if project.get("sync_method") in ("AUTO_CLOCK_OCR","DOR_JSON","COMBINED_DOR_JSON") else "MANUAL_TWO_ANCHORS"
                sync_report={"method":method,"status":"USER_SUPPLIED","match_identity":"NOT_VERIFIED"}
                if method in ("DOR_JSON","COMBINED_DOR_JSON"):
                    sync_report["status"]=method+"_OFFSET"
                    # Combined identity was verified by the GUI gate
                    # before production (prepare() itself does not
                    # re-verify the roster/kill comparison).
                    sync_report["match_identity"]=(
                        "SAME_MATCH_VERIFIED_BEFORE_PRODUCTION"
                        if method=="COMBINED_DOR_JSON" else
                        "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED")
                    sync_report["sync_offset_seconds"]=sync.video0-sync.match0
            if sync.video1>vf/FPS:raise PlanError("sync anchor outside video duration")
            events=scan_rows(load_json(project["events_json"]))
    aliases=project.get("player_aliases")
    if not isinstance(aliases,list) or not aliases or not all(
            isinstance(a,str) and a.strip() for a in aliases):
        raise PlanError("対象プレイヤーの名前（player_aliases）が空です")
    events, manual_rows=_merge_manual_events(project,events)
    if recording_only:
        # Manual kills are the only event source in this mode. Zero
        # events here means there is nothing to build a montage from;
        # stop with a clear message instead of make_plan()'s generic
        # no-kills error.
        if not events:
            raise PlanError("録画のみモードでは手動キルが少なくとも1件必要です。先にキル時刻を追加してください")
        # A manual kill exactly at the end of the recording maps to
        # frame == total_frames, which impacts() rejects with a generic
        # error. Reject it here with the reason. Kills past the end
        # are handled by the normal warn-and-drop path (_manual_outcome
        # reports outside_sync_anchors), so only the exact boundary
        # needs this guard.
        for row in manual_rows:
            t=row.get("time")
            if isinstance(t,(int,float)) and t==sync.match1:
                raise PlanError(f"手動キル（試合時刻{t}秒）が録画の終わり（{sync.match1}秒）とちょうど同じ時刻です。録画の長さより前にしてください")
    if replay_only:
        # Same boundary guard as recording-only: a manual kill exactly
        # at the replay end maps to frame == total_frames, which
        # impacts() rejects with a generic error. Kills past the end
        # keep the normal warn-and-drop path (_manual_outcome).
        for row in manual_rows:
            t=row.get("time")
            if isinstance(t,(int,float)) and t==sync.match1:
                raise PlanError(f"手動キル（試合時刻{t}秒）がリプレイの終わり（{sync.match1}秒）とちょうど同じ時刻です。リプレイの長さより前にしてください")
    progress("イベントと録画時刻を対応付け中")
    selected=impacts(events,aliases,sync,vf,exclude_event_ids=exclude_event_ids)
    if not selected and exclude_event_ids:
        # The exclusion left no kill for the plan. Fail loudly with
        # a clear reason instead of make_plan()'s generic no-kills
        # error, so the user
        # knows to check a kill back in the kill list.
        raise PlanError("キルを除外した結果、対象のキルが残りませんでした。キル一覧でチェックを入れたキルがあるか確認してください")
    manual_applied, manual_dropped=_manual_outcome(
        manual_rows,selected,aliases,sync,progress)
    overrides=project.get("preferences",{})
    try:
        prefs=Preferences(**overrides)
    except TypeError as exc:
        raise PlanError(f"制作設定（preferences）が不正です：{exc}") from exc
    reference_report={"status":"NOT_REGISTERED"}
    if reference:
        if reference.startswith(("https://","http://")):
            reference_report={"status":"URL_REGISTERED_NOT_FETCHED"}
        else:
            progress("参考動画のテンポ・色・動きの傾向を分析中")
            stats=analyze_reference(reference,ffmpeg,ffprobe)
            reference_report=stats.to_dict()
            # Only adapt coarse shot pacing, not the reference's frames or style identity.
            if stats.median_candidate_interval and "pre" not in overrides and "post" not in overrides:
                pace=max(.80,min(1.30,stats.median_candidate_interval/(prefs.pre+prefs.post)))
                # fix63: the old post cap (1.0s) predates the
                # 1.2s standard post-roll and crushed it even
                # at pace 1.0 whenever a reference was
                # registered.  Scale both rolls by the same
                # pace, capped only by the Preferences ranges
                # (pre <= 5, post <= 3); importance_lengths()
                # still caps the per-scene post at 3.0.
                prefs=replace(prefs,pre=round(min(5.0,prefs.pre*pace),3),post=round(min(3.0,prefs.post*pace),3))
                reference_report["pace_scale"]=round(pace,3)
                reference_report["pace_pre_seconds"]=prefs.pre
                reference_report["pace_post_seconds"]=prefs.post
    # fix78: per-phase timing inside prepare() so the log shows
    # where the minutes went (section choice / beat analysis /
    # planning), not just one prepare total.
    prepare_phases={}
    _phase_t0=time.monotonic()
    start, sec, section_result=_select_music_section(
        project,selected,prefs,music,music_info,ffmpeg,progress)
    prepare_phases["music_section_seconds"]=round(
        time.monotonic()-_phase_t0,3)
    # fix39: a section outside the file (stale preset values, a
    # shorter song than last time) is clamped into range instead
    # of stopping production with an English error. The clamp is
    # logged in Japanese and recorded in the plan.
    file_seconds=media.duration(music_info,"audio")
    clamped_start,clamped_sec,was_clamped=_clamp_music_section(
        start,sec,file_seconds)
    if was_clamped:
        progress(
            "注意：楽曲の区間がファイルの範囲外だったため、"
            f"開始{clamped_start:.1f}秒・長さ{clamped_sec:.1f}秒に"
            "自動で直しました")
        section_result=dict(section_result)
        section_result["start"]=clamped_start
        section_result["duration"]=clamped_sec
        section_result["clamped"]=True
        start,sec=clamped_start,clamped_sec
    # fix78: short section -> shrink kill margins (auto scope
    # only) so more kills fit instead of shipping ~3 shots.
    prefs, short_music_record=adapt_preferences_for_short_music(prefs,sec)
    if short_music_record["applied"]:
        progress(short_music_record["reason"])
    _phase_t0=time.monotonic()
    progress("楽曲のビート・音量変化を分析中")
    tool_config=optional_config(project)
    tool_reports=[]
    # fix78: reuse a cached successful Beat This! analysis for
    # the same file version + section instead of re-running it.
    _analysis_cache_params={"start":round(float(start),3),
                            "seconds":round(float(sec),3)}
    _cached_analysis=None
    if "beats" not in project and tool_config.get("beat_this",True):
        _cached=music_cache.cache_get(
            music,"beat_this_analysis",_analysis_cache_params)
        if _cached and isinstance(_cached.get("beats"),list) \
                and _cached["beats"] \
                and isinstance(_cached.get("energy"),list) \
                and _cached["energy"]:
            try:
                _cached_analysis=MusicAnalysis(
                    tuple(float(b) for b in _cached["beats"]),
                    float(_cached["bpm"]),float(_cached["confidence"]),
                    tuple(float(v) for v in _cached["energy"]),
                    downbeats=tuple(float(b) for b in
                                    _cached.get("downbeats") or ()))
            except (TypeError,ValueError,KeyError):
                _cached_analysis=None
    if "beats" in project:
        analysis=supplied_beats(project["beats"],sec);method="SUPPLIED"
        tool_reports.append({"tool":"beat_this","status":"SKIPPED_SUPPLIED_BEATS","reason":""})
    elif _cached_analysis is not None:
        analysis=_cached_analysis;method="BEAT_THIS"
        tool_reports.append({"tool":"beat_this","status":"CACHE_HIT",
                             "reason":"前回の解析結果を再利用しました"})
        progress("音ハメ：前回のビート解析結果を使います")
    else:
        # Optional Beat This! first (beats + downbeats); any missing
        # package/model/invalid output falls back to the existing
        # heuristic analysis and never stops production.
        beat_result, beat_report = analyze_beat_this(
            music, ffmpeg, sec, start, tool_config)
        if beat_result is None and beat_report.get("status") in (
                "NOT_INSTALLED", "FAILED"):
            # fix49: 1714 silently fell back to heuristic
            # estimation (downbeat_count=0, no record why).
            # The free download was approved 2026-12-13, so
            # when the launch-time setup did not complete,
            # finish it here once and retry -- production
            # must actually use Beat This!, not just have it
            # installed on paper.  Opt-outs are honoured.
            from . import beat_this_env
            if beat_this_env.beat_this_disabled() or \
                    beat_this_env.auto_setup_disabled():
                beat_report = dict(beat_report)
                beat_report["reason"] = (
                    str(beat_report.get("reason") or "")
                    + "／自動導入は無効化設定のため実行せず")[:500]
            if not beat_this_env.beat_this_disabled() and not \
                    beat_this_env.auto_setup_disabled():
                progress("音ハメ：Beat This!が未導入／未完了のため、"
                         "ここで導入してから解析します"
                         "（無料ダウンロード・初回のみ）")
                try:
                    beat_this_env.run_setup(progress)
                    beat_result, beat_report = analyze_beat_this(
                        music, ffmpeg, sec, start, tool_config)
                except Exception as exc:
                    # fix50: 1816 fell back with no reason in
                    # diagnostics.  Record the setup failure
                    # itself, not just the log line.
                    beat_report = {
                        "tool": "beat_this",
                        "status": "SETUP_FAILED",
                        "reason": f"{type(exc).__name__}: {exc}"[:500],
                    }
                    progress(f"音ハメ：Beat This!の導入に失敗したため"
                             f"従来推定で制作します（{exc}）")
        tool_reports.append(beat_report)
        if beat_result is not None:
            progress("音ハメ：Beat This!でビートを解析しました")
        else:
            progress("音ハメ：従来推定でビートを解析します"
                     f"（Beat This!：{beat_report.get('status')}"
                     + (f"／{beat_report.get('reason')}"
                        if beat_report.get("reason") else "")
                     + "）")
        if beat_result is not None:
            try:
                energy=energy_curve(media.decode_pcm(music,ffmpeg,sec,start))
                analysis=MusicAnalysis(
                    tuple(beat_result["beats"]), beat_result["bpm"],
                    beat_result["confidence"], energy,
                    downbeats=tuple(beat_result["downbeats"]))
                method="BEAT_THIS"
            except Exception:
                analysis=media.decode_music(music,ffmpeg,sec,start)
                method="HEURISTIC_SPECTRAL_FLUX"
                tool_reports[-1]={"tool":"beat_this","status":"FAILED",
                                  "reason":"energy decode failed"}
        else:
            analysis=media.decode_music(music,ffmpeg,sec,start);method="HEURISTIC_SPECTRAL_FLUX"
    if method=="BEAT_THIS" and _cached_analysis is None:
        # Only a fresh successful Beat This! result is cached; a
        # heuristic fallback must not stick (see music_cache).
        music_cache.cache_put(
            music,"beat_this_analysis",_analysis_cache_params,{
                "beats":[round(float(b),4) for b in analysis.beats],
                "downbeats":[round(float(b),4)
                             for b in getattr(analysis,"downbeats",())],
                "bpm":float(analysis.bpm),
                "confidence":float(analysis.confidence),
                "energy":[round(float(v),4) for v in analysis.energy]})
    prepare_phases["music_analysis_seconds"]=round(
        time.monotonic()-_phase_t0,3)
    prepare_phases["music_analysis_cache_hit"]=bool(
        _cached_analysis is not None)
    _phase_t0=time.monotonic()
    climax_result, climax_energy = _detect_climax(music, ffmpeg, sec, start, analysis, method)
    finale_project = project
    if section_result.get("mode") == "AUTO" and section_result.get("override_used"):
        # The override was already consumed as a file-absolute drop
        # for the section choice; it is not a section-relative time,
        # so the finale uses the section detection instead of
        # re-applying it (re-applying would raise PlanError whenever
        # the override lies outside the short auto-selected section).
        finale_project = {k: v for k, v in project.items()
                          if k != "climax_override"}
    climax_frame = _climax_frame(climax_result, finale_project, sec)
    plan=make_plan(selected,sync,vf,analysis.beats,int(sec*FPS+1e-6),prefs,analysis.energy_at,
                   climax_frame=climax_frame,
                   downbeat_times=getattr(analysis,"downbeats",()) or None)
    if project.get("dor_clips"):
        apply_clip_sources(plan,project["dor_clips"])
    prepare_phases["planning_seconds"]=round(
        time.monotonic()-_phase_t0,3)
    plan["prepare_phase_seconds"]=prepare_phases
    plan["short_music_adaptation"]=short_music_record
    # fix78: say it in the log when the planned length already
    # disagrees with the music section (checked again after
    # capture truncation in production.produce).
    mismatch=duration_mismatch(plan,sec)
    plan["duration_mismatch"]=mismatch
    if mismatch["warning"]:
        plan.setdefault("warnings",[]).append(mismatch["warning"])
    # Beat-alignment fallback warnings (extended pre-roll / plain
    # timing) go to the production log; the plan keeps them too.
    for warning in plan.get("warnings",[]):
        progress(f"注意：{warning}")
    plan["climax_analysis"]=climax_to_dict(climax_result, climax_energy)
    # Round the stored curve to 3 decimals (~15KB even for a 900s
    # song) and fill in the finale decision make_plan() just made.
    if plan["climax_analysis"]["energy"]:
        plan["climax_analysis"]["energy"]=[
            round(float(v), 3) for v in plan["climax_analysis"]["energy"]]
    plan["climax_analysis"]["used_for_finale"]=plan["climax_finale"]["used"]
    plan["climax_analysis"]["finale_beat"]=plan["climax_finale"]["finale_beat"]
    plan["music_section"]=section_result
    plan["manual_events_applied"]=manual_applied
    plan["manual_events_dropped"]=manual_dropped
    plan["music_analysis"]={"method":method,"bpm":analysis.bpm,"periodicity":analysis.confidence,
                             "instrument_separation":"NOT_RUN","start_seconds":start,
                             "tempo_map":[[round(float(s),3),round(float(b),3)]
                                         for s,b in analysis.tempo_map],
                             "downbeats":[round(float(b),3) for b in
                                          getattr(analysis,"downbeats",())]}
    plan["sync_analysis"]=sync_report
    plan["input_mode"]=input_mode
    plan["output_mode"]=output_mode_of(project)
    plan["source_event_count"]=len(selected)
    plan["excluded_death_ids"]=[e.event_id for e in selected if e.role=="death" and not prefs.include_deaths]
    plan["registered_replay"]=bool(replay) and not recording_only
    plan["registered_reference"]=bool(reference)
    plan["reference_analysis"]=reference_report
    plan["scope"]="REPLAY_ONLY_CAPTURE" if replay_only else "RECORDING_PREVIEW_ONLY"
    plan["capture_handoff"]=draft_handoff(plan,sync,bool(replay) and not recording_only)
    # Step 4: structured rule-based automatic judgment (per-shot
    # effects / camera policy with reasons).  Attached to every plan
    # so preview, production and the manifest share one calculation;
    # it is applied only when effects おまかせ is selected, and a
    # later AI layer can edit this structure (fallback stays RULES).
    # Optional PySceneDetect motion input.  Missing package or a
    # failed measurement leaves judgment exactly as before.
    motion, motion_report = measure_scene_motion(
        plan, video, tool_config)
    tool_reports.append(motion_report)
    if motion:
        plan["scene_motion"]=motion
    plan["optional_tools"]=optional_report(tool_config, tool_reports)
    plan["auto_judgment"]=build_auto_judgment(plan)
    return video,music,plan,ffmpeg,ffprobe,start


def create(project,output,ffmpeg=None,ffprobe=None,progress=lambda s:None):
    # Recording preview needs a recording. Replay-only has none, so
    # there is no preview to render; produce() is the only entry point.
    if project.get("input_mode")=="replay_only":
        raise PlanError("リプレイモードにプレビューはありません。produce() を使ってください")
    video,music,plan,ffmpeg,ffprobe,start=prepare(project,ffmpeg,ffprobe,progress)
    qa=media.render(video,music,output,plan,ffmpeg,ffprobe,music_start=start,progress=progress)
    return {"status":"PASS_RECORDING_PREVIEW_ONLY","plan":plan,"qa":qa,
            "windows_replay_capture":"NOT_RUN","formal_montage_acceptance":False}


def revise_plan(plan,begin_seconds,end_seconds,*,camera_factor=None,grade=None):
    """Plan-only partial edit. Preserve outside shots byte-for-byte as JSON values.
    Actual partial re-render/cached capture is a separate later milestone.
    """
    import copy
    if not isinstance(plan,dict) or plan.get("schema")!="AC_MONTAGE_PLAN_V1" \
            or type(plan.get("duration_frames")) is not int \
            or plan["duration_frames"]<=0 \
            or not isinstance(plan.get("shots"),list) or not plan["shots"]:
        raise PlanError("invalid plan")
    begin=number(begin_seconds,"begin");end=number(end_seconds,"end")
    if not 0<=begin<end<=plan["duration_frames"]/FPS+.000001:raise PlanError("invalid revision range")
    if camera_factor is None and grade is None:raise PlanError("revision has no requested change")
    if camera_factor is not None and not 0<=number(camera_factor,"camera factor")<=1.6:raise PlanError("camera factor 0–1.6")
    if grade is not None and not 0<=number(grade,"grade")<=1:raise PlanError("grade 0–1")
    out=copy.deepcopy(plan);changed=[]
    for shot in out["shots"]:
        # whole intersecting shot is the smallest safe unit; expose actual scope.
        if shot["output_start"]/FPS>=end or shot["output_end"]/FPS<=begin:continue
        if grade is not None:shot["grade"]=float(grade)
        if camera_factor is not None:
            for k in shot["camera"]["scene_keyframes"]:
                for axis,limit in (("yaw",45.),("zoom",12.),("fov",7.)):
                    k[axis]=round(max(-limit,min(limit,k[axis]*camera_factor)),4)
        changed.append(shot["shot_id"])
    if "capture_handoff" in out:
        out["capture_handoff"]={"schema":"AC_MONTAGE_CAPTURE_HANDOFF_V1",
            "status":"STALE_REBUILD_REQUIRED","recorded":False,"visual_qa":"NOT_RUN"}
    out["status"]="REVISED_PLAN_ONLY"
    out["revision"]={"changed_shots":changed,"rendered":False}
    return out
