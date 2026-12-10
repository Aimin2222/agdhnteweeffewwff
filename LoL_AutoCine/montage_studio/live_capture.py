"""Explicit, synchronous replay-capture host. No automatic launch or installation."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import sys
import threading
import wave
import math

from . import media
from .capture_bridge import bind_capture_arguments, draft_handoff
from .planner import FPS, PlanError, Sync, norm, number
from .production_render import cutaway_ranges

CAMERA_KEYS=("selectionName","cameraMode","cameraAttached","selectionOffset","cameraRotation","fieldOfView")


def validate_capture_options(options):
    if options is None:return None
    if not isinstance(options,dict) or set(options)!={"scope","confirmed_same_replay","confirmed_exclusive","approved"}:
        raise PlanError("撮影設定の形式が不正")
    if options["scope"] not in ("scan","first","all","auto","changed"):
        raise PlanError("撮影対象が不正")
    if options["confirmed_same_replay"] is not True or options["confirmed_exclusive"] is not True:
        raise PlanError("同一ROFLの再生・他のカメラアプリ停止を本人確認してください")
    ledger=options["approved"]
    if not isinstance(ledger,dict) or (options["scope"]!="scan" and not ledger) or any(k not in ("BLUE","RED") or v!=["third"] for k,v in ledger.items()):
        raise PlanError("実機で承認したサイド別third設定が必要です")
    return options


def _cancel(stop):
    if stop is not None and stop.is_set():raise PlanError("CANCELLED_NO_RETRY")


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


def _capture_ready(api):
    pb=api.playback();state=api.render()
    t=number(pb.get("time"),"playback time");length=number(pb.get("length"),"replay length")
    if not (pb.get("paused") is True and pb.get("seeking") is False and
            number(pb.get("speed"),"playback speed")==1 and 0<=t<=length<=7200):
        raise PlanError("対応リプレイを一時停止・1xにしてください")
    # Restore only a known attached top view. Do not try to restore an unknown
    # free camera position or rewrite arbitrary replay render properties.
    if (not isinstance(state,dict) or state.get("cameraMode")!="top" or state.get("cameraAttached") is not True or
            not isinstance(state.get("selectionName"),str) or not state["selectionName"] or
            not all(k in state for k in CAMERA_KEYS)):
        raise PlanError("元のカメラを俯瞰・対象固定にしてから撮影してください")
    for key in ("selectionOffset","cameraRotation"):
        if not isinstance(state[key],dict) or set(state[key])!={"x","y","z"}:raise PlanError("元カメラ状態不明")
        for v in state[key].values():number(v,key)
    if not 1<=number(state["fieldOfView"],"FOV")<=180:raise PlanError("元FOV不明")
    return t,length,{k:state[k] for k in CAMERA_KEYS}


def _restore(api,snapshot):
    t,length,state=snapshot
    api.set_playback(paused=True,speed=1.)
    actual=api.seek(t)
    if abs(number(actual,"restored seek")-t)>.8:raise PlanError("RESTORE_HOLD: 再生位置")
    api.set_render(**state)
    pb=api.playback();now=api.render()
    if not (pb.get("paused") is True and pb.get("seeking") is False and
            abs(number(pb.get("time"),"restored time")-t)<=.8 and
            number(pb.get("speed"),"restored speed")==1 and
            abs(number(pb.get("length"),"restored length")-length)<=.05 and
            now.get("cameraMode")==state["cameraMode"] and now.get("cameraAttached") is True and
            norm(now.get("selectionName"))==norm(state["selectionName"])):
        raise PlanError("RESTORE_HOLD: Replay状態")
    try:
        off=all(abs(float(now["selectionOffset"][k])-float(state["selectionOffset"][k]))<=2 for k in ("x","y","z"))
        rot=all(abs((float(now["cameraRotation"][k])-float(state["cameraRotation"][k])+180)%360-180)<=.5 for k in ("x","y","z"))
        fov=abs(float(now["fieldOfView"])-float(state["fieldOfView"]))<=.5
    except (KeyError,ValueError,TypeError,OverflowError) as e:
        raise PlanError("RESTORE_HOLD: カメラ状態") from e
    if not (off and rot and fov):raise PlanError("RESTORE_HOLD: カメラ数値不一致")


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
    from core.audio import PreferredGameAudio
    from core.capture import WGCWindowSource, find_lol_hwnd
    from core.jobs import record_one_clip
    from core.players import parse_players
    from core.replay_api import ReplayAPI
    from core.scanner import scan_kills
    if find_lol_hwnd() is None:raise PlanError("LoLリプレイのウィンドウがありません")
    if require_capture and not PreferredGameAudio._helper_path().is_file():raise PlanError("既存LoL専用音声ヘルパーがありません（自動導入なし）")
    return Backend(ReplayAPI(),WGCWindowSource,scan_kills,parse_players,record_one_clip,PreferredGameAudio)


def capture_selection(plan,scope,shot_ids=None,handoff=None):
    """Per-shot filming decision shared by production and preview.

    ``auto`` （おまかせ, combined design step 2) films only shots whose
    capture proposal is ready (WAIT_LIVE_EVIDENCE) and which have a
    cutaway range of at least 12 frames outside the protected kill
    moment.  Every other shot stays recording footage, with the
    reason recorded here so the GUI log and the manifest can explain
    it.  ``first``/``all`` keep their existing meaning: the shots are
    selected whether or not they are filmable, and capture_shots()
    still stops loudly when a selected shot cannot be filmed.
    """
    if scope not in ("off","scan","first","all","auto","changed"):
        raise PlanError("撮影対象が不正")
    shots=plan.get("shots") if isinstance(plan,dict) else None
    if not isinstance(shots,list) or not shots:
        raise PlanError("撮影計画にショットがありません")
    if handoff is None:
        handoff=plan.get("capture_handoff") or {}
    status={}
    if isinstance(handoff,dict):
        for row in handoff.get("shots") or []:
            if isinstance(row,dict) and row.get("shot_id") is not None:
                status[row["shot_id"]]=row
    changed=set(shot_ids or ())
    selection=[]
    for index,shot in enumerate(shots):
        shot_id=shot.get("shot_id") if isinstance(shot,dict) else None
        row=status.get(shot_id) or {}
        try:
            ranges=[[int(a),int(b)] for a,b in cutaway_ranges(shot)]
        except Exception:
            ranges=[]
        if row.get("status")=="WAIT_REPLAY":
            reason="リプレイ未登録のため撮影できません"
        elif row.get("status")!="WAIT_LIVE_EVIDENCE":
            detail=str(row.get("reason") or row.get("status") or "不明")
            reason=f"撮影計画HOLD（{detail}）"
        elif not ranges:
            reason=("切替区間なし（キル前後の保護区間を除くと"
                    "12フレーム以上の区間がありません）")
        else:
            reason=None
        filmable=reason is None
        if scope=="auto":
            selected=filmable
        elif scope=="first":
            selected=index==0
            if not selected and reason is None:
                reason="撮影範囲firstのため対象外"
        elif scope=="all":
            selected=True
        elif scope=="changed":
            selected=shot_id in changed
            if not selected and reason is None:
                reason="部分撮影の対象外"
        elif scope=="scan":
            selected=False
            if reason is None:
                reason="イベント取得のみ（撮影なし）"
        else:  # off
            selected=False
            if reason is None:
                reason="撮影off"
        selection.append({"shot_id":shot_id,"selected":bool(selected),
                          "filmable":bool(filmable),
                          "reason":None if selected and filmable else reason,
                          "cutaway_ranges":ranges})
    return selection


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
    plan["capture_handoff"]=handoff
    shots=plan["shots"]
    if opts["scope"]=="changed":
        if not shot_ids:raise PlanError("部分撮影範囲なし")
    elif shot_ids is not None:raise PlanError("部分撮影にはscope=changedが必要")
    selection=capture_selection(plan,opts["scope"],shot_ids,handoff)
    by_id={s["shot_id"]:s for s in shots}
    select=[by_id[row["shot_id"]] for row in selection if row["selected"]]
    if opts["scope"]=="changed" and set(shot_ids)!={s["shot_id"] for s in select}:
        raise PlanError("不明な部分撮影範囲")
    if opts["scope"]=="auto":
        # おまかせ (design step 2): film what can be filmed, keep the
        # rest as recording footage, and say why -- in the log here
        # and in the manifest via plan["capture_selection"].  When
        # nothing can be filmed, combined production stops instead
        # of silently becoming a recording-only production.
        plan["capture_selection"]={"scope":"auto","shots":selection}
        skipped=[row for row in selection if not row["selected"]]
        for row in skipped:
            progress(f"撮影おまかせ：{row['shot_id']}は録画映像のまま"
                     f"（{row['reason']}）")
        if not select:
            reasons="／".join(f"{row['shot_id']}: {row['reason']}"
                              for row in skipped)
            raise PlanError(
                "撮影できるショットがありません"
                f"（{reasons}）。録画だけの制作へは自動で切り替えません。"
                "キルの選択を変えるか、「録画だけ」を明示的に選んでください")
        progress(f"撮影おまかせ：{len(select)}ショットを3D撮影、"
                 f"{len(skipped)}ショットは録画映像のまま")
    elif not select or any(not row["filmable"] for row in selection
                           if row["selected"]):
        raise PlanError("撮影計画または切替区間にHOLDがあります")
    export=load_json(project["events_json"]);events=scan_rows(export)
    if not isinstance(export,dict) or export.get("complete") is not True or not 0<number(export.get("length"),"export length")<=7200:
        raise PlanError("元の完全スキャンJSONが必要です")
    _event_map(events)
    _cancel(stop)
    backend=backend or windows_backend();api=backend.api
    state=None;source=None;changed=False; results={}
    try:
        state=_capture_ready(api)
        if abs(state[1]-float(export["length"]))>.05:raise PlanError("スキャン前リプレイ長不一致")
        aliases=project["player_aliases"]
        def target_player(roster):
            players=backend.players(roster)
            matches=[p for p in players if all(norm(a) in p.aliases() for a in aliases)]
            if len(matches)!=1 or not aliases or len(players)!=10:
                raise PlanError("10人のリプレイから対象1名を一意に確認できません")
            return matches[0]
        player=target_player(api.playerlist())
        side="RED" if player.team in ("CHAOS","RED") else "BLUE"
        if opts["approved"].get(side)!=["third"]:raise PlanError("対象サイドの事前目視QA承認なし")
        # No live scan before identity/side/preconditions.
        progress("LoLリプレイの全イベントを再照合中")
        changed=True
        scan=backend.scan(api,player,stop=stop,scan_speed=8.,progress=lambda *_:None,event_mode="both")
        _cancel(stop);match_scan(export,events,scan)
        if target_player(api.playerlist())!=player:raise PlanError("スキャン後の対象変更")
        requests=[bind_capture_arguments(s,sync,events,scan,player,aliases,opts["approved"],
                    same_replay_confirmed=True) for s in select]
        source=backend.source_factory()
        source.start()
        for i,req in enumerate(requests):
            _cancel(stop)
            if target_player(api.playerlist())!=player or abs(number(api.playback().get("length"),"length")-state[1])>.05:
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
                if changed and state is not None:_restore(api,state)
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
        state=_capture_ready(api)
        aliases=project["player_aliases"]
        def select():
            players=backend.players(api.playerlist())
            valid=[p for p in players if aliases and all(norm(a) in p.aliases() for a in aliases)]
            if len(players)!=10 or len(valid)!=1:raise PlanError("対象プレイヤー一意性HOLD")
            return valid[0]
        player=select()
        progress("既存LoLスキャナからイベントを取得中")
        changed=True
        scan=backend.scan(api,player,stop=stop,scan_speed=8.,progress=lambda *_:None,event_mode="both")
        _cancel(stop)
        if scan.complete is not True or abs(number(scan.length,"scan length")-state[1])>.05 or select()!=player:
            raise PlanError("イベント取得未完了/リプレイ変更")
        _event_map(scan.events)
        result={"schema":"AC_MONTAGE_EVENT_EXPORT_V1","complete":True,"length":scan.length,
                "events":scan.events,"identity":"OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED"}
    finally:
        try:
            if changed and state is not None:_restore(api,state)
        finally:api.close()
    import json
    with Path(dest).open("x",encoding="utf-8") as f:
        json.dump(result,f,ensure_ascii=False,allow_nan=False)
    return result
