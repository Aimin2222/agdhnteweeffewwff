"""Explicit, synchronous replay-capture host. No automatic launch or installation."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import sys
import threading
import wave
import math
import time

from . import media
from .capture_bridge import bind_capture_arguments, draft_handoff
from .planner import FPS, PlanError, Sync, norm, number
from .production_render import cutaway_ranges

CAMERA_KEYS=("selectionName","cameraMode","cameraAttached","selectionOffset","cameraRotation","fieldOfView")


def validate_capture_options(options):
    if options is None:return None
    if not isinstance(options,dict) or set(options)!={"scope","confirmed_same_replay","confirmed_exclusive","approved"}:
        raise PlanError("撮影設定の形式が不正")
    if options["scope"] not in ("scan","first","all","changed"):
        raise PlanError("撮影対象が不正")
    if options["confirmed_same_replay"] is not True or options["confirmed_exclusive"] is not True:
        raise PlanError("同一ROFLの再生・他のカメラアプリ停止を本人確認してください")
    ledger=options["approved"]
    if not isinstance(ledger,dict) or (options["scope"]!="scan" and not ledger) or any(k not in ("BLUE","RED") or v!=["third"] for k,v in ledger.items()):
        raise PlanError("実機で承認したサイド別third設定が必要です")
    return options


def _cancel(stop):
    if stop is not None and stop.is_set():raise PlanError("CANCELLED_NO_RETRY")


def _scan_progress(progress,message):
    previous=-1
    def report(pct,*_):
        nonlocal previous
        step=int(max(0,min(100,pct))//5)
        if step!=previous:
            previous=step
            progress(f"{message} {step*5}%")
    return report


def _event_map(rows):
    if not isinstance(rows,list) or not rows:raise PlanError("Completeイベント記録が必要です")
    out={}
    for row in rows:
        if not isinstance(row,dict):raise PlanError("不正イベント")
        eid=row.get("event_id")
        if type(eid) is not int or eid<0 or eid in out:raise PlanError("イベントID重複/不正")
        killer,victim,assists=row.get("killer"),row.get("victim"),row.get("assisters")
        if not (isinstance(killer,str) and isinstance(victim,str) and norm(killer) and norm(victim) and
                isinstance(assists,list) and all(isinstance(x,str) and norm(x) for x in assists)):
            raise PlanError("不正イベント参加者")
        t=number(row.get("time"),"event time")
        if t<0:raise PlanError("不正イベント時刻")
        out[eid]=(t,norm(killer),norm(victim),tuple(sorted(norm(x) for x in assists)))
    return out


def match_scan(export,expected,scan):
    """Full ChampionKill set + length, not only the planned target's kills."""
    if not isinstance(export,dict) or export.get("complete") is not True or scan.complete is not True:
        raise PlanError("元スキャン/新スキャンのcompleteが必要です")
    length=number(export.get("length"),"export length")
    if not 0<length<=7200 or abs(number(scan.length,"fresh length")-length)>.05:
        raise PlanError("リプレイ長不一致")
    a,b=_event_map(expected),_event_map(scan.events)
    if set(a)!=set(b) or any(abs(a[k][0]-b[k][0])>0.00002 or a[k][1:]!=b[k][1:] for k in a):
        raise PlanError("同一試合イベント確認HOLD")


def _playback_snapshot(api):
    pb=api.playback()
    if not isinstance(pb,dict):raise PlanError("Replay API再生状態を取得できません")
    t=number(pb.get("time"),"playback time");length=number(pb.get("length"),"replay length")
    speed=number(pb.get("speed"),"playback speed")
    if not (type(pb.get("paused")) is bool and pb.get("seeking") is False and
            0<=t<=length<=7200 and length>0 and 0<speed<=16):
        raise PlanError("リプレイの再生状態が不明/シーク中です。安定後に実行してください")
    return t,length,pb["paused"],speed


def _camera_snapshot(api):
    # Only supported, round-trippable render fields; never guess unknown modes.
    state=api.render()
    if not isinstance(state,dict):raise PlanError("Replay APIカメラ状態を取得できません")
    if (state.get("cameraMode") not in ("top","fps") or
            type(state.get("cameraAttached")) is not bool or
            not isinstance(state.get("selectionName"),str) or
            (state["cameraAttached"] and not state["selectionName"]) or
            not all(k in state for k in CAMERA_KEYS)):
        raise PlanError("3D撮影の元カメラ状態を安全に復元できません（mode/attached/selectionNameを確認）")
    keys=CAMERA_KEYS if state["cameraAttached"] else CAMERA_KEYS+("cameraPosition",)
    for key in keys:
        if key in ("selectionOffset","cameraRotation","cameraPosition"):
            if not isinstance(state.get(key),dict) or set(state[key])!={"x","y","z"}:raise PlanError("元カメラ座標不明")
            for v in state[key].values():number(v,key)
    if not 1<=number(state["fieldOfView"],"FOV")<=180:raise PlanError("元FOV不明")
    return {k:deepcopy(state[k]) for k in keys}


def _check_paused(api,length):
    t,n,paused,speed=_playback_snapshot(api)
    if not (paused and speed==1 and abs(n-length)<=.05):
        raise PlanError("Replay API一時停止・1x設定の確認HOLD")
    return t


def _prepare_playback(api,snapshot):
    api.set_playback(paused=True,speed=1.)
    _check_paused(api,snapshot[1])


def _prepare_camera(api,player):
    sel=player.selection_name or player.champion
    if not sel:raise PlanError("撮影対象のカメラ識別名がありません")
    # Same supported top-view setup as the existing recorder's mirror restore.
    api.set_render(selectionName=sel,cameraMode="top",cameraAttached=True,
                   selectionOffset={"x":0.,"y":0.,"z":0.},fieldOfView=65.)
    now=api.render()
    try:
        ok=(now.get("cameraMode")=="top" and now.get("cameraAttached") is True and
            norm(now.get("selectionName")) in player.aliases() and
            all(abs(number(now["selectionOffset"][k],"offset"))<=2 for k in ("x","y","z")) and
            abs(number(now["fieldOfView"],"FOV")-65)<=.5)
    except (AttributeError,KeyError,TypeError,PlanError):ok=False
    if not ok:raise PlanError("自動カメラ準備の独立GET不一致HOLD")


def _verify_camera(api,state):
    now=api.render()
    try:
        ok=(now.get("cameraMode")==state["cameraMode"] and
            now.get("cameraAttached") is state["cameraAttached"] and
            isinstance(now.get("selectionName"),str) and norm(now["selectionName"])==norm(state["selectionName"]) and
            all(abs(number(now["selectionOffset"][k],"offset")-state["selectionOffset"][k])<=2 for k in ("x","y","z")) and
            all(abs((number(now["cameraRotation"][k],"rotation")-state["cameraRotation"][k]+180)%360-180)<=.5 for k in ("x","y","z")) and
            abs(number(now["fieldOfView"],"FOV")-state["fieldOfView"])<=.5)
        if "cameraPosition" in state:
            ok=ok and all(abs(number(now["cameraPosition"][k],"position")-state["cameraPosition"][k])<=2 for k in ("x","y","z"))
    except (AttributeError,KeyError,TypeError,PlanError):ok=False
    if not ok:raise PlanError("RESTORE_HOLD: カメラ状態/数値の不一致")


def _restore(api,snapshot,*,camera=None,identity_ok):
    t,length,paused,speed=snapshot
    # Don't write into a different replay. A failed restore denies output.
    pb=api.playback()
    if abs(number(pb.get("length"),"restore length")-length)>.05 or not identity_ok():
        raise PlanError("RESTORE_HOLD: リプレイ変更")
    api.set_playback(paused=True,speed=1.)
    actual=api.seek(t)
    if abs(number(actual,"restored seek")-t)>.8:raise PlanError("RESTORE_HOLD: 再生位置")
    if camera is not None:
        api.set_render(**camera)
        _verify_camera(api,camera)
    if abs(_check_paused(api,length)-t)>.8:raise PlanError("RESTORE_HOLD: 停止位置")
    start=time.monotonic()
    if not paused or speed!=1:api.set_playback(paused=paused,speed=speed)
    now,n,p,s=_playback_snapshot(api)
    elapsed=time.monotonic()-start
    if not (p is paused and abs(s-speed)<1e-6 and abs(n-length)<=.05 and
            max(0,t-.8)<=now<=min(length,t+.8+(0 if paused else speed*elapsed))):
        raise PlanError("RESTORE_HOLD: 元の再生状態不一致")


def validate_take(take,raw,request,ffmpeg,ffprobe):
    """Measured capture timing and isolated native WAV; visual QA remains separate."""
    rig=take.rig
    if (rig is None or rig.mode!="fps" or rig.fell_back or not rig.third or
            take.cam_errors!=0):
        raise PlanError("撮影カメラのfallback/エラーHOLD")
    n=request.expected_frames
    d=n/FPS
    if abs(number(take.duration,"take duration")-d)>.10:
        raise PlanError("撮影実時間差HOLD")
    events=take.qa_event_times
    if not isinstance(events,list) or len(events)!=len(request.kills):
        raise PlanError("撮影イベント時刻の証拠不足")
    deltas=[]
    for ev,kill in zip(events,request.kills):
        if not isinstance(ev,(list,tuple)) or not ev:raise PlanError("撮影イベント時刻不正")
        delta=number(ev[0],"event observation")-(kill.time-request.start)
        if abs(delta)>.10:raise PlanError("撮影イベント同期差HOLD")
        deltas.append(round(delta,6))
    prob=media.probe(raw,ffprobe,count=True);v=media.stream(prob,"video")
    try:frames=int(v["nb_read_frames"]);fps=float(Fraction(v["avg_frame_rate"]))
    except (KeyError,ValueError,ZeroDivisionError) as exc:raise PlanError("撮影フレーム計測なし") from exc
    if not (n<=frames<=n+6 and abs(fps-60)<.03 and v.get("codec_name")=="h264" and
            abs(media.duration(prob,"video")-frames/FPS)<=.05):
        raise PlanError("撮影フレーム数/速度HOLD")
    wav=raw.with_suffix(".wav")
    if take.audio_path is None or Path(take.audio_path).resolve()!=wav.resolve() or not wav.is_file():
        raise PlanError("LoL専用WAV未取得")
    off=number(take.audio_offset,"native audio offset")
    with wave.open(str(wav),"rb") as reader:
        audio_seconds=reader.getnframes()/reader.getframerate()
        rate=reader.getframerate()
        if reader.getnchannels()<1 or reader.getsampwidth()<1:raise PlanError("ネイティブWAV不正")
        if not 0<=off<=3 or audio_seconds<off+d-.10:raise PlanError("LoL専用音声の収録時間不足")
    # Decode raw picture before accepting it as an input to the renderer.
    media.call([ffmpeg,"-hide_banner","-v","error","-xerror","-nostdin","-protocol_whitelist","file,pipe",
                "-i",raw,"-map","0:v:0","-an","-f","null","-"],timeout=1200)
    return {"status":"PASS_CAPTURE_MEASUREMENT_ONLY","frames":frames,"fps":fps,
            "expected_frames":n,"event_offset_seconds":deltas,"native_audio_seconds":audio_seconds,
            "native_audio_rate":rate,"native_audio_offset":off,
            "native_audio":"REQUIRED_AND_PRESENT_NOT_VISUALLY_VERIFIED",
            "visual_subject_qa":"NOT_RUN"}


@dataclass(frozen=True)
class Backend:
    api: object
    source_factory: object
    scan: object
    players: object
    record: object
    audio_factory: object


def windows_backend(require_capture=True):
    if sys.platform!="win32":raise PlanError("Windows + LoL実リプレイのみ撮影できます")
    from core.players import parse_players
    from core.replay_api import ReplayAPI
    from core.scanner import scan_kills
    if not require_capture:
        # Event acquisition needs only the local replay data API, never WGC/audio.
        return Backend(ReplayAPI(),None,scan_kills,parse_players,None,None)
    from core.audio import PreferredGameAudio
    from core.capture import WGCWindowSource, find_lol_hwnd
    from core.jobs import record_one_clip
    if find_lol_hwnd() is None:raise PlanError("LoLリプレイのウィンドウがありません")
    if not PreferredGameAudio._helper_path().is_file():raise PlanError("既存LoL専用音声ヘルパーがありません（自動導入なし）")
    return Backend(ReplayAPI(),WGCWindowSource,scan_kills,parse_players,record_one_clip,PreferredGameAudio)


def capture_shots(project,plan,options,root,ffmpeg,ffprobe,*,shot_ids=None,stop=None,progress=lambda s:None,backend=None):
    """Explicit selected-shot host. Never accepts commands or paths from model.
    The caller must hold the Studio process lock and supply a fresh confirmation.
    """
    from .project import load_json,scan_rows
    opts=validate_capture_options(options)
    if opts is None or opts["scope"]=="scan":return {}
    if not project.get("replay"):raise PlanError("対象ROFLの登録が必要です")
    media.local_file(project["replay"],{".rofl"})
    sync=Sync(**plan["capture_handoff"]["sync_anchors"])
    handoff=draft_handoff(plan,sync,True)
    shots=plan["shots"]
    if opts["scope"]=="changed":
        if not shot_ids:raise PlanError("部分撮影範囲なし")
        select=[s for s in shots if s["shot_id"] in shot_ids]
        if set(shot_ids)!={s["shot_id"] for s in select}:raise PlanError("不明な部分撮影範囲")
    elif shot_ids is not None:raise PlanError("部分撮影にはscope=changedが必要")
    elif opts["scope"]=="first":select=shots[:1]
    else:select=shots
    status={r["shot_id"]:r["status"] for r in handoff["shots"]}
    if not select or any(status.get(s["shot_id"])!="WAIT_LIVE_EVIDENCE" or not cutaway_ranges(s) for s in select):
        raise PlanError("撮影計画または切替区間にHOLDがあります")
    export=load_json(project["events_json"]);events=scan_rows(export)
    if not isinstance(export,dict) or export.get("complete") is not True or not 0<number(export.get("length"),"export length")<=7200:
        raise PlanError("元の完全スキャンJSONが必要です")
    _event_map(events)
    _cancel(stop)
    backend=backend or windows_backend();api=backend.api
    state=None;camera=None;source=None;changed=False;camera_changed=False; results={}
    try:
        state=_playback_snapshot(api)
        if abs(state[1]-float(export["length"]))>.05:raise PlanError("スキャン前リプレイ長不一致")
        aliases=project["player_aliases"]
        def target_player(players):
            matches=[p for p in players if all(norm(a) in p.aliases() for a in aliases)]
            if len(matches)!=1 or not aliases or len(players)!=10:
                raise PlanError("10人のリプレイから対象1名を一意に確認できません")
            return matches[0]
        roster=deepcopy(backend.players(api.playerlist()))
        player=target_player(roster)
        def identity_ok():return backend.players(api.playerlist())==roster
        side="RED" if player.team in ("CHAOS","RED") else "BLUE"
        if opts["approved"].get(side)!=["third"]:raise PlanError("対象サイドの事前目視QA承認なし")
        camera=_camera_snapshot(api)
        _cancel(stop)
        # No live scan before identity/side/preconditions.
        progress("LoLリプレイの全イベントを再照合中")
        changed=True
        _prepare_playback(api,state)
        scan=backend.scan(api,player,stop=stop,scan_speed=8.,progress=_scan_progress(progress,"イベント照合中"),event_mode="both")
        _cancel(stop);match_scan(export,events,scan)
        if not identity_ok():raise PlanError("スキャン後の対象変更")
        requests=[bind_capture_arguments(s,sync,events,scan,player,aliases,opts["approved"],
                    same_replay_confirmed=True) for s in select]
        _cancel(stop)
        _prepare_playback(api,state)
        actual=api.seek(requests[0].start)
        if abs(number(actual,"camera preparation seek")-requests[0].start)>.8 or not identity_ok():
            raise PlanError("自動カメラ準備位置/対象不一致HOLD")
        _check_paused(api,state[1])
        progress("撮影対象・カメラを自動設定中")
        camera_changed=True
        _prepare_camera(api,player)
        source=backend.source_factory()
        source.start()
        for i,req in enumerate(requests):
            _cancel(stop)
            if not identity_ok() or abs(number(api.playback().get("length"),"length")-state[1])>.05:
                raise PlanError("撮影途中のリプレイ/対象変更")
            raw=root/(req.shot_id+"-capture.mp4")
            if raw.exists() or raw.with_suffix(".wav").exists():raise PlanError("撮影出力上書き拒否")
            tpl=req.template
            tpl.name="CameraQA Montage "+req.shot_id  # existing measured observer
            # Preserve current HUD; no extra environment mutation.
            tpl.hide_hud=False
            progress(f"3D撮影中 {i+1}/{len(requests)}")
            take=backend.record(api,source,player,tpl,req.start,req.end,list(req.kills),raw,
                                stop,progress,backend.audio_factory)
            _cancel(stop)
            info=validate_take(take,raw,req,ffmpeg,ffprobe)
            results[req.shot_id]={"video":raw.name,"audio":raw.with_suffix(".wav").name,"qa":info}
    finally:
        try:
            if source is not None:source.stop()
        finally:
            try:
                if changed and state is not None:_restore(api,state,camera=camera if camera_changed else None,identity_ok=identity_ok)
            finally:api.close()
    return results


def collect_event_export(project,options,dest,*,stop=None,progress=lambda s:None,backend=None):
    """Create a source event file on a user-confirmed, already-open replay.
    This is not independent ROFL-content identity proof. For hybrid, capture
    later performs a fresh full scan comparison after analysis.
    """
    opts=validate_capture_options(options)
    if opts is None or opts["scope"]=="changed":raise PlanError("新規イベント取得の確認が必要")
    if not project.get("replay"):raise PlanError("ROFLを登録してください")
    media.local_file(project["replay"],{".rofl"})
    _cancel(stop)
    backend=backend or windows_backend(require_capture=False);api=backend.api
    state=None;changed=False
    try:
        state=_playback_snapshot(api)
        aliases=project["player_aliases"]
        def select(players):
            valid=[p for p in players if aliases and all(norm(a) in p.aliases() for a in aliases)]
            if len(players)!=10 or len(valid)!=1:raise PlanError("対象プレイヤー一意性HOLD")
            return valid[0]
        roster=deepcopy(backend.players(api.playerlist()))
        player=select(roster)
        def identity_ok():return backend.players(api.playerlist())==roster
        _cancel(stop)
        progress("既存LoLスキャナからイベントを取得中（カメラ設定不要）")
        changed=True
        _prepare_playback(api,state)
        scan=backend.scan(api,player,stop=stop,scan_speed=8.,progress=_scan_progress(progress,"イベント取得中"),event_mode="both")
        _cancel(stop)
        if scan.complete is not True or abs(number(scan.length,"scan length")-state[1])>.05 or not identity_ok():
            raise PlanError("イベント取得未完了/リプレイ変更")
        _event_map(scan.events)
        result={"schema":"AC_MONTAGE_EVENT_EXPORT_V1","complete":True,"length":scan.length,
                "events":scan.events,"identity":"OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED",
                "camera_control":"NOT_USED_SCAN_ONLY","playback_restore":"VERIFIED_BEFORE_EXPORT"}
    finally:
        try:
            if changed and state is not None:_restore(api,state,identity_ok=identity_ok)
        finally:api.close()
    import json
    with Path(dest).open("x",encoding="utf-8") as f:
        json.dump(result,f,ensure_ascii=False,allow_nan=False)
    return result
