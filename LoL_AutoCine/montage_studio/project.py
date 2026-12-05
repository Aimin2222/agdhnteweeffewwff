"""Project registration and single-run orchestration for recording preview."""
from __future__ import annotations

import json
from dataclasses import replace

from . import media
from .capture_bridge import draft_handoff
from .reference import analyze_reference
from .music import supplied_beats
from .planner import FPS, Preferences, Sync, impacts, make_plan, number, PlanError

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
    if ("sync" in project)==("clock_ocr" in project):
        raise PlanError("choose exactly one of manual sync or local clock OCR")
    if "clock_ocr" in project:
        from .sync_ocr import read_clock_sync
        sync,sync_report=read_clock_sync(video,source_info,project["clock_ocr"],ffmpeg,progress)
    else:
        sync=Sync(**project["sync"])
        sync_report={"method":"MANUAL_TWO_ANCHORS","status":"USER_SUPPLIED","match_identity":"NOT_VERIFIED"}
    if sync.video1>vf/FPS:raise PlanError("sync anchor outside video duration")
    events=scan_rows(load_json(project["events_json"]))
    aliases=project["player_aliases"]
    if not isinstance(aliases,list) or not all(isinstance(a,str) for a in aliases):
        raise PlanError("player_aliases must be a list of strings")
    progress("イベントと録画時刻を対応付け中")
    selected=impacts(events,aliases,sync,vf)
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
