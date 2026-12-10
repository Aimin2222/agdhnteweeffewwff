"""Project registration and single-run orchestration for recording preview."""
from __future__ import annotations

import json
from dataclasses import replace

from . import media
from .capture_bridge import draft_handoff
from .manual_edit import load_manual_file
from .manual_events import ManualEventError, merge_events
from .reference import analyze_reference
from .music import supplied_beats
from .planner import FPS, Preferences, Sync, impacts, make_plan, norm, number, PlanError

VIDEO={".mp4",".mov",".mkv",".avi",".webm"}
AUDIO={".wav",".mp3",".flac",".m4a",".aac",".ogg",".opus",".mp4"}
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


def prepare(project,ffmpeg=None,ffprobe=None,progress=lambda s:None):
    if not isinstance(project,dict) or project.get("schema")!="AC_MONTAGE_PROJECT_V1":
        raise PlanError("unsupported project schema")
    ffmpeg,ffprobe=media.tools(ffmpeg,ffprobe)
    video=media.local_file(project["recording"],VIDEO)
    music=media.local_file(project["music"],AUDIO)
    # ROFL is registered only. A local reference is analyzed separately below.
    replay=project.get("replay")
    if replay:media.local_file(replay,{".rofl"})
    reference=project.get("reference","")
    if not isinstance(reference,str):raise PlanError("invalid reference metadata")
    source_info=media.probe(video,ffprobe);music_info=media.probe(music,ffprobe)
    media.stream(source_info,"audio")  # never silently discard game audio
    vf=int(media.duration(source_info,"video")*FPS+1e-6)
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
            raise PlanError(f"自動同期に失敗しました：{exc}。手動アンカーを入力してください") from exc
    else:
        sync=Sync(**project["sync"])
        # The GUI may pre-detect the sync and pass it as manual anchors;
        # sync_method records that honestly instead of MANUAL_TWO_ANCHORS.
        method=project.get("sync_method") if project.get("sync_method")=="AUTO_CLOCK_OCR" else "MANUAL_TWO_ANCHORS"
        sync_report={"method":method,"status":"USER_SUPPLIED","match_identity":"NOT_VERIFIED"}
    if sync.video1>vf/FPS:raise PlanError("sync anchor outside video duration")
    events=scan_rows(load_json(project["events_json"]))
    aliases=project["player_aliases"]
    if not isinstance(aliases,list) or not all(isinstance(a,str) for a in aliases):
        raise PlanError("player_aliases must be a list of strings")
    events, manual_rows=_merge_manual_events(project,events)
    progress("イベントと録画時刻を対応付け中")
    selected=impacts(events,aliases,sync,vf)
    manual_applied, manual_dropped=_manual_outcome(
        manual_rows,selected,aliases,sync,progress)
    overrides=project.get("preferences",{})
    prefs=Preferences(**overrides)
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
                prefs=replace(prefs,pre=round(prefs.pre*pace,3),post=round(prefs.post*pace,3))
                reference_report["pace_scale"]=round(pace,3)
    start=number(project.get("music_start",0.),"music_start")
    available=media.duration(music_info,"audio")-start
    sec=number(project.get("music_duration",min(available,900)),"music_duration")
    if start<0 or sec<4 or sec>min(available,900)+1e-6:raise PlanError("music section outside file / 4–900s")
    progress("楽曲のビート・音量変化を分析中")
    if "beats" in project:
        analysis=supplied_beats(project["beats"],sec);method="SUPPLIED"
    else:
        analysis=media.decode_music(music,ffmpeg,sec,start);method="HEURISTIC_SPECTRAL_FLUX"
    plan=make_plan(selected,sync,vf,analysis.beats,int(sec*FPS+1e-6),prefs,analysis.energy_at)
    plan["manual_events_applied"]=manual_applied
    plan["manual_events_dropped"]=manual_dropped
    plan["music_analysis"]={"method":method,"bpm":analysis.bpm,"periodicity":analysis.confidence,
                             "instrument_separation":"NOT_RUN","start_seconds":start}
    plan["sync_analysis"]=sync_report
    plan["source_event_count"]=len(selected)
    plan["excluded_death_ids"]=[e.event_id for e in selected if e.role=="death" and not prefs.include_deaths]
    plan["registered_replay"]=bool(replay)
    plan["registered_reference"]=bool(reference)
    plan["reference_analysis"]=reference_report
    plan["scope"]="RECORDING_PREVIEW_ONLY"
    plan["capture_handoff"]=draft_handoff(plan,sync,bool(replay))
    return video,music,plan,ffmpeg,ffprobe,start


def create(project,output,ffmpeg=None,ffprobe=None,progress=lambda s:None):
    video,music,plan,ffmpeg,ffprobe,start=prepare(project,ffmpeg,ffprobe,progress)
    qa=media.render(video,music,output,plan,ffmpeg,ffprobe,music_start=start,progress=progress)
    return {"status":"PASS_RECORDING_PREVIEW_ONLY","plan":plan,"qa":qa,
            "windows_replay_capture":"NOT_RUN","formal_montage_acceptance":False}


def revise_plan(plan,begin_seconds,end_seconds,*,camera_factor=None,grade=None):
    """Plan-only partial edit. Preserve outside shots byte-for-byte as JSON values.
    Actual partial re-render/cached capture is a separate later milestone.
    """
    import copy
    if plan.get("schema")!="AC_MONTAGE_PLAN_V1":raise PlanError("invalid plan")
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
