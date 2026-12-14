"""Explicit, synchronous replay-capture host. No automatic launch.

The one automatic repair is restoring the bundled LoL audio helper
(tools/bin/lol_audio_helper.exe) from its base64 bundle when the
binary itself is missing; see _restore_audio_helper().
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import base64
import hashlib
import os
import re
import sys
import tempfile
import threading
import time
import wave
import math

from core.replay_api import (
    ReplayApiError,
    connection_lost_message,
    is_connection_error,
)
from . import media
from .capture_bridge import SCENE_STYLES, bind_capture_arguments, draft_handoff
from .cursor_park import CursorPark
from .hud import hide_hud, restore_hud
from .planner import (ALL_KILL_SCENES_DROPPED_WARNING, FPS, PlanError,
                      Sync, norm, number, truncate_plan)
from .production_render import cutaway_ranges
from .render_fx import RenderFxSession

CAMERA_KEYS=("selectionName","cameraMode","cameraAttached","selectionOffset","cameraRotation","fieldOfView")


class CaptureSyncOffsetError(PlanError):
    """Event-sync offset that head-seek correction cannot fix.

    Distinct from other filming failures so capture_shots() can
    retake that one shot once before giving up on it (truncate /
    stop).  Carries the measured deltas for the log.
    """

    def __init__(self,message,deltas=()):
        super().__init__(message)
        self.deltas=tuple(deltas)


# Event-sync tolerance after correction: the residual per-event
# error must stay within the old +/-0.10s bound.  The mean offset
# itself may be larger -- it is removed by seeking the filmed MP4
# head (capture_offset) -- up to EVENT_SYNC_CORRECTION_MAX and up
# to the spare footage actually present in the take.
EVENT_SYNC_TOLERANCE=0.10
EVENT_SYNC_CORRECTION_MAX=1.0

# fix59 E dark/buried-frame gate retake: one retake per shot
# with safer camera params (elevation +8deg, distance x1.15)
# when the converted take's sampled mean luma stays under the
# camera_diagnostics threshold for >=2 consecutive samples.
DARK_RETAKE_ELEVATION_BONUS_DEG=8.0
DARK_RETAKE_DISTANCE_SCALE=1.15


def _is_dark_take(info):
    """True when take QA measured a buried/dark take (fix59 E)."""
    qa=(info or {}).get("dark_qa") if isinstance(info,dict) else None
    return bool(isinstance(qa,dict) and qa.get("buried_dark"))


def _apply_dark_retake_params(tpl):
    """Safer camera params for the dark retake, on the template.

    Elevation +8deg (third_elev and any directional
    elev_start/elev_end) and distance x1.15 (third_dist), so
    both the sequence path and the conventional fallback film
    the retake safer; _build_take_sequence additionally raises
    the elevation floor by the same bonus.  Returns the record
    stored in dark_qa.  Never raises: a template without a
    numeric field simply keeps that field."""
    record={"elevation_bonus_deg":DARK_RETAKE_ELEVATION_BONUS_DEG,
            "distance_scale":DARK_RETAKE_DISTANCE_SCALE}
    for attr in ("third_elev","elev_start","elev_end"):
        value=getattr(tpl,attr,None)
        if isinstance(value,(int,float)) and not isinstance(value,bool):
            record[attr+"_before"]=float(value)
            setattr(tpl,attr,float(value)
                    +DARK_RETAKE_ELEVATION_BONUS_DEG)
            record[attr+"_after"]=float(getattr(tpl,attr))
    value=getattr(tpl,"third_dist",None)
    if isinstance(value,(int,float)) and not isinstance(value,bool):
        record["third_dist_before"]=float(value)
        tpl.third_dist=float(value)*DARK_RETAKE_DISTANCE_SCALE
        record["third_dist_after"]=float(tpl.third_dist)
    return record


def _annotate_dark_retake(info,first_dark_qa,kept_attempt,safer,
                          second_failure=None):
    """Record the dark-retake outcome in the kept take's QA."""
    if not isinstance(info,dict):
        return info
    qa=info.get("dark_qa")
    if not isinstance(qa,dict):
        qa={}
        info["dark_qa"]=qa
    record={"attempts":2,"kept_attempt":kept_attempt,
            "first_dark_qa":first_dark_qa,
            "safer_params":safer}
    if second_failure is not None:
        record["second_failure"]=str(second_failure)
    qa["retake"]=record
    if qa.get("buried_dark"):
        qa["accepted_over_limit"]=True
    return info


def take_overhead_allowance(expected_seconds):
    """How much longer than the shot a take may run.

    Recorder start/stop overhead is roughly constant, but the
    PC finale take measured +1.887s on a 6.383s shot
    (2026-12-11) -- the lolnam slow envelope, now disabled in
    fixed_auto (core/camera.py speed_at), plus recorder
    overhead.  The allowance therefore scales: max(1.0s, 35% of
    the shot).  Overshoot is trimmed by the renderer and the
    event-sync residual is the real alignment evidence, so a
    long take is only rejected when it is not plausibly the
    planned shot at all.  Short takes (missing footage) still
    stop at -0.10s."""
    return max(1.0, 0.35 * float(expected_seconds))


def take_frame_allowance(expected_frames):
    """Frame-count twin of take_overhead_allowance."""
    return max(60, math.ceil(0.35 * int(expected_frames)))


def validate_capture_options(options):
    if options is None:return None
    if not isinstance(options,dict) or set(options)!={"scope","confirmed_same_replay","confirmed_exclusive","approved"}:
        raise PlanError("撮影設定の形式が不正")
    if options["scope"] not in ("scan","first","all","auto","changed"):
        raise PlanError("撮影対象が不正")
    if options["confirmed_same_replay"] is not True or options["confirmed_exclusive"] is not True:
        raise PlanError("同一ROFLの再生・他のカメラアプリ停止を本人確認してください")
    ledger=options["approved"]
    if not isinstance(ledger,dict) or (options["scope"]!="scan" and not ledger) or any(
            k not in ("BLUE","RED") or not isinstance(v,(list,tuple)) or not v
            or any(style not in SCENE_STYLES for style in v)
            for k,v in ledger.items()):
        raise PlanError("実機で承認したサイド別の撮影カメラ設定が必要です")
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


# Same tolerance as the combined same-match verification
# (combined_flow.SAME_MATCH_TIME_TOLERANCE): two separate scans of the
# same replay can differ by small time/assist notation differences,
# which must not stop filming when count/order/killer/victim match.
MATCH_SCAN_TIME_TOLERANCE=0.5


def match_scan(export,expected,scan):
    """Full ChampionKill set + length, not only the planned target's kills.

    Paired by time order (not event_id), aligned with the combined
    same-match verification: count, killer and victim must match and
    every time difference must be within 0.5s.  Assist-only
    differences do not stop filming (they do not change which match
    this is, and the same-match verification already passed); they
    are counted in the returned summary for the log.  Replay length
    agreement and complete scans remain required.
    """
    if not isinstance(export,dict) or export.get("complete") is not True or scan.complete is not True:
        raise PlanError("元スキャン/新スキャンのcompleteが必要です")
    length=number(export.get("length"),"export length")
    if not 0<length<=7200 or abs(number(scan.length,"fresh length")-length)>.05:
        raise PlanError("リプレイ長不一致"
                        f"（元{length:.2f}秒／新{number(scan.length,'fresh length'):.2f}秒）")
    a=sorted(_event_map(expected).values(),key=lambda v:v[0])
    b=sorted(_event_map(scan.events).values(),key=lambda v:v[0])
    if len(a)!=len(b):
        # Same subset rule as the combined verification: the smaller
        # side must be an order-preserving subset of the larger
        # (same killer/victim, <=0.5s) covering at least half of it.
        smaller,larger=(a,b) if len(a)<len(b) else (b,a)
        pairs=[];index=0;ok=True
        for row in smaller:
            found=None
            while index<len(larger):
                other=larger[index];index+=1
                if row[1:3]==other[1:3] and abs(other[0]-row[0])<=MATCH_SCAN_TIME_TOLERANCE:
                    found=other;break
                if other[0]-row[0]>MATCH_SCAN_TIME_TOLERANCE:
                    break
            if found is None:
                ok=False;break
            pairs.append((row,found))
        if not ok or len(smaller)<max(3,(len(larger)+1)//2):
            raise PlanError("同一試合イベント確認HOLD：キル件数が違います"
                            f"（元{len(a)}件／新{len(b)}件）。"
                            "同じ試合のリプレイを開いているか確認してください")
        return {"events":len(larger),
                "max_time_diff":max(abs(x[0]-y[0]) for x,y in pairs),
                "assist_diffs":sum(1 for x,y in pairs if x[3]!=y[3]),
                "subset":True,
                "missing":len(larger)-len(smaller)}
    diffs=[abs(x[0]-y[0]) for x,y in zip(a,b)]
    bad=[i+1 for i,(x,y) in enumerate(zip(a,b)) if x[1:3]!=y[1:3]]
    if bad:
        i=bad[0]-1
        raise PlanError("同一試合イベント確認HOLD：キラー／被害者が違う"
                        f"キルがあります（{len(bad)}件、最初は{bad[0]}件目："
                        f"元{a[i][1]}→{a[i][2]}／新{b[i][1]}→{b[i][2]}）。"
                        "同じ試合のリプレイを開いているか確認してください")
    if diffs and max(diffs)>MATCH_SCAN_TIME_TOLERANCE:
        i=diffs.index(max(diffs))
        raise PlanError("同一試合イベント確認HOLD：キル時刻の差が大きすぎます"
                        f"（最大{max(diffs):.2f}秒、{i+1}件目）。"
                        "同じ試合のリプレイを開いているか確認してください")
    return {"events":len(a),
            "max_time_diff":max(diffs) if diffs else 0.0,
            "assist_diffs":sum(1 for x,y in zip(a,b) if x[3]!=y[3])}


# Camera wording follows the LoL replay screen: the starting state
# we prepare is the manual camera (top view) locked onto the target
# player; the filming itself uses the automatic third-person camera
# that follows the target (capture_bridge STYLE="third").
MANUAL_CAMERA_LABEL="手動カメラ（上からの視点）"
FILMING_CAMERA_LABEL="自動カメラ・三人称（対象を追従）"


def _target_selection_name(player):
    """selectionName for the chosen target (same rule as camera.py)."""
    return (getattr(player,"selection_name","") or
            getattr(player,"champion","") or "")


def _player_aliases(player):
    if hasattr(player,"aliases"):
        try:return set(player.aliases())
        except Exception:pass
    return {norm(getattr(player,k,"")) for k in
            ("name","riot_id","summoner","champion","selection_name")
            if getattr(player,k,"")}


def _target_label(player):
    label=getattr(player,"label",None)
    if callable(label):
        try:return label()
        except Exception:pass
    return (getattr(player,"champion","") or getattr(player,"name","")
            or _target_selection_name(player) or "対象")


def _capture_ready(api,player=None):
    """Verify the prepared starting state; never writes anything.

    Paused at 1x, manual camera (top view) attached to the target.
    Nothing is written back after scan/capture (see _leave_paused):
    seek/set_render restore writes are suspected of crashing the
    LoL client on the real machine.  The one set_render we do send
    is the pre-capture preparation in _prepare_capture_state(),
    mirroring what camera.attach_to_player() already sends.
    """
    pb=api.playback();state=api.render()
    t=number(pb.get("time"),"playback time");length=number(pb.get("length"),"replay length")
    if not (pb.get("paused") is True and pb.get("seeking") is False and
            number(pb.get("speed"),"playback speed")==1 and 0<=t<=length<=7200):
        raise PlanError("リプレイを一時停止・1倍速にできませんでした"
                        f"（一時停止={pb.get('paused')}／速度={pb.get('speed')}"
                        f"／シーク中={pb.get('seeking')}）")
    if (not isinstance(state,dict) or state.get("cameraMode")!="top" or state.get("cameraAttached") is not True or
            not isinstance(state.get("selectionName"),str) or not state["selectionName"] or
            not all(k in state for k in CAMERA_KEYS)):
        raise PlanError(f"{MANUAL_CAMERA_LABEL}で対象を追従する状態にできませんでした"
                        f"（cameraMode={state.get('cameraMode') if isinstance(state,dict) else state}"
                        f"／cameraAttached={state.get('cameraAttached') if isinstance(state,dict) else '-'}"
                        f"／selectionName={state.get('selectionName') if isinstance(state,dict) else '-'}）")
    if player is not None and norm(state["selectionName"]) not in _player_aliases(player):
        raise PlanError(f"{MANUAL_CAMERA_LABEL}の追従対象が選択した対象"
                        f"（{_target_label(player)}）になっていません"
                        f"（現在のselectionName={state['selectionName']}）")
    for key in ("selectionOffset","cameraRotation"):
        if not isinstance(state[key],dict) or set(state[key])!={"x","y","z"}:
            raise PlanError("カメラ状態（selectionOffset/cameraRotation）を読み取れませんでした")
        for v in state[key].values():number(v,key)
    if not 1<=number(state["fieldOfView"],"FOV")<=180:
        raise PlanError("カメラの視野角（fieldOfView）を読み取れませんでした")
    return t,length,{k:state[k] for k in CAMERA_KEYS}


def _prepare_capture_state(api,player,progress=lambda s:None,*,
                           expected_length=None,attempts=3,interval=.25):
    """Auto-prepare pause/1x + manual camera following the target.

    The target is the already-selected player, so the user no longer
    has to set the replay camera by hand before filming.  Writes are
    sent only for whatever is not already in the desired state (an
    already-prepared replay gets no set_playback/set_render at all),
    then the state is read back and verified; only a state that
    still does not match after retrying stops production, with the
    actual values in the message.
    """
    selection=_target_selection_name(player)
    if not selection:
        raise PlanError("選択した対象のカメラ追従名（selectionName）を決められませんでした")
    aliases=_player_aliases(player)
    wrote=False
    for attempt in range(max(1,attempts)):
        pb=api.playback();state=api.render()
        if expected_length is not None:
            length=number(pb.get("length"),"replay length")
            if abs(length-float(expected_length))>.05:
                raise PlanError("スキャン前リプレイ長不一致")
        need_playback=not (pb.get("paused") is True and pb.get("speed")==1)
        need_render=not (isinstance(state,dict) and
                         state.get("cameraMode")=="top" and
                         state.get("cameraAttached") is True and
                         isinstance(state.get("selectionName"),str) and
                         norm(state["selectionName"]) in aliases)
        if not need_playback and not need_render and pb.get("seeking") is False:
            break
        if pb.get("seeking") is True:
            # Wait for the seek to settle before writing/verify.
            if attempt+1<attempts and interval>0:time.sleep(interval)
            continue
        if need_playback:
            api.set_playback(paused=True,speed=1.);wrote=True
        if need_render:
            api.set_render(selectionName=selection,cameraMode="top",
                           cameraAttached=True);wrote=True
        if attempt+1<attempts and interval>0:time.sleep(interval)
    state=_capture_ready(api,player)
    if wrote:
        progress(f"リプレイのカメラを自動設定しました：{MANUAL_CAMERA_LABEL}で"
                 f"{_target_label(player)}を追従、一時停止・1倍速")
    else:
        progress(f"リプレイのカメラは設定済みです：{MANUAL_CAMERA_LABEL}で"
                 f"{_target_label(player)}を追従、一時停止・1倍速")
    return state


def _leave_paused(api):
    """Leave the replay paused at 1x, like the trial scanner does.

    Deliberately no seek back to the pre-scan position and no
    set_render camera write-back: on the real machine the LoL
    client crashed outright (no error message) after production
    started, and those restore writes -- which the trial app never
    sends -- are the prime suspect.  The scanner itself already
    ends paused at 1x, so this is only a safety net for paths that
    may leave playback running (failed scan, filming).  Best
    effort: if the client is already gone, swallowing the error
    keeps the production result (or the original failure) intact.
    """
    try:
        api.set_playback(paused=True,speed=1.)
    except Exception:
        pass


def _take_camera_diagnostics(take):
    """Director samples from the filming backend, or None.

    The backend (core/jobs.py on the PC) may attach diagnostics()
    output or the director itself to the take; accept either and
    never fail filming over diagnostics."""
    try:
        raw=getattr(take,"camera_diagnostics",None)
        if callable(raw):raw=raw()
        if isinstance(raw,dict):return raw
        director=getattr(take,"director",None)
        diag=getattr(director,"diagnostics",None)
        if callable(diag):
            raw=diag()
            if isinstance(raw,dict):return raw
    except Exception:
        pass
    return None


def validate_take(take,raw,request,ffmpeg,ffprobe,progress=lambda s:None):
    """Measured capture timing and isolated native WAV; visual QA remains separate.

    The event-sync delta is the primary timing evidence: it proves
    where the take sits relative to the planned replay time.  A
    positive mean delta (filmed footage lags the shot timeline --
    recorder head overhead) is not a failure by itself: the
    renderer seeks that much off the filmed MP4 head
    (capture_offset), so the take is usable as long as the
    correction is actually possible:

    * mean offset <= 1.0s -- the same bound as the duration/frame
      overhead allowance and the renderer's capture_offset range;
      beyond it the take is not the planned shot;
    * mean offset <= spare footage in the file, (frames - n - 1)
      / 60 -- seeking consumes the head, and what remains must
      still cover the whole shot (one frame of safety for seek
      rounding).  2026-12-11 PC shot-004 measured +0.342s with
      about +0.79s of overhead, i.e. well inside its spare;
    * every event's residual after removing the mean stays within
      +/-0.10s -- a head seek shifts the whole take, it cannot fix
      per-event drift, and 0.10s is negligible against the
      -1.2/+1.4s protected gameplay window around the kill.

    A negative mean beyond -0.10s cannot be corrected by a head
    seek (there is no footage before the file start), and neither
    can an offset beyond the spare footage; both raise
    CaptureSyncOffsetError so the caller retakes that shot once
    before truncating/stopping.  The recorded wall-clock duration
    only has to cover the shot -- recorder start/stop overhead
    makes real takes longer than the shot, and the renderer trims
    the filmed MP4 to the shot frame count (trim=end_frame), so
    overshoot is dropped in editing.  A take that is too SHORT is
    missing footage and still stops; a take far too long is not
    the planned shot and also stops.
    """
    rig=take.rig
    style=getattr(getattr(request,"template",None),"style",None)
    if style=="cinema_top":
        # 俯瞰 is the manual top camera: core attach returns
        # RigInfo(mode="top", third=False) for it, so the
        # third-person check below rejected every top take
        # (PC 2026-12-12: both shots' 俯瞰 dropped).  A top take
        # is valid when the top rig held without falling back.
        if (rig is None or rig.mode!="top" or rig.fell_back or
                take.cam_errors!=0):
            raise PlanError("撮影カメラ（手動カメラ・上からの視点）が成立しなかったため停止しました")
    elif (rig is None or rig.mode!="fps" or rig.fell_back or not rig.third or
            take.cam_errors!=0):
        raise PlanError("撮影カメラ（自動カメラ・三人称）が成立しなかったため停止しました")
    n=request.expected_frames
    d=n/FPS
    measured=number(take.duration,"take duration")
    if measured<d-.10:
        raise PlanError(
            f"撮影実時間不足HOLD：実測{measured:.3f}秒／期待{d:.3f}秒"
            f"（{measured-d:+.3f}秒）で、ショットの素材が足りません")
    allowance=take_overhead_allowance(d)
    if measured>d+allowance:
        raise PlanError(
            f"撮影実時間超過HOLD：実測{measured:.3f}秒／期待{d:.3f}秒"
            f"（{measured-d:+.3f}秒）で、録画オーバーヘッドの許容"
            f"（+{allowance:.1f}秒）を超えています")
    events=take.qa_event_times
    if not isinstance(events,list) or len(events)!=len(request.kills):
        raise PlanError("撮影イベント時刻の証拠不足")
    observed=[];deltas=[]
    for ev,kill in zip(events,request.kills):
        if not isinstance(ev,(list,tuple)) or not ev:raise PlanError("撮影イベント時刻不正")
        expected=kill.time-request.start
        seen=number(ev[0],"event observation")
        observed.append((seen,expected))
        deltas.append(round(seen-expected,6))
    prob=media.probe(raw,ffprobe,count=True);v=media.stream(prob,"video")
    try:frames=int(v["nb_read_frames"]);fps=float(Fraction(v["avg_frame_rate"]))
    except (KeyError,ValueError,ZeroDivisionError) as exc:raise PlanError("撮影フレーム計測なし") from exc
    # Frame overshoot matches the duration allowance above
    # (max(60, 35% of n) frames; 2026-12-11 PC takes overshot
    # +0.742s and +1.887s with event sync fine); the renderer
    # trims to n frames.
    frame_allowance=take_frame_allowance(n)
    if not (n<=frames<=n+frame_allowance and abs(fps-60)<.03 and v.get("codec_name")=="h264" and
            abs(media.duration(prob,"video")-frames/FPS)<=.05):
        raise PlanError(
            f"撮影フレーム数/速度HOLD：実測{frames}フレーム／"
            f"期待{n}〜{n+frame_allowance}フレーム、{fps:.3f}fps（期待60fps）、"
            f"コーデック{v.get('codec_name')}（期待h264）、"
            f"映像長{media.duration(prob,'video'):.3f}秒")
    # Head-seek correction decision (see docstring).  The applied
    # correction is the mean delta, clamped at 0 for a small
    # negative mean (within tolerance, nothing to seek).
    mean=sum(deltas)/len(deltas) if deltas else 0.
    # The correction actually applied is the mean, limited by the
    # 1.0s cap and by the spare footage (one frame of safety for
    # seek rounding).  What decides usability is the residual
    # after that applied correction: a take with no spare and no
    # offset needs no correction at all, and a partly-applied
    # correction is fine while the residual stays in tolerance.
    spare=max(0.,(frames-n-1)/FPS)
    correction=min(max(0.,mean),EVENT_SYNC_CORRECTION_MAX,spare)
    residuals=[delta-correction for delta in deltas]
    residual_max=max((abs(r) for r in residuals),default=0.)
    correctable=(mean>=-EVENT_SYNC_TOLERANCE and
                 residual_max<=EVENT_SYNC_TOLERANCE)
    if not correctable:
        # Report the worst event (largest absolute delta) with its
        # measured/expected values, plus why correction cannot fix
        # this take.
        index=max(range(len(deltas)),key=lambda i:abs(deltas[i])) if deltas else 0
        seen,expected=observed[index] if observed else (0.,0.)
        if mean<-EVENT_SYNC_TOLERANCE:
            why="撮影映像が計画より進んでいて、頭を切り取る補正では直せません"
        elif mean>EVENT_SYNC_CORRECTION_MAX:
            why=(f"ずれが補正上限{EVENT_SYNC_CORRECTION_MAX:.1f}秒を"
                 "超えています")
        elif mean>spare:
            why=(f"補正に必要な{mean:.3f}秒に対して撮影素材の"
                 f"余裕が{spare:.3f}秒しかありません")
        else:
            why=(f"補正後もイベントごとのずれが最大"
                 f"{residual_max:.3f}秒残ります"
                 f"（許容±{EVENT_SYNC_TOLERANCE:.2f}秒）")
        raise CaptureSyncOffsetError(
            f"撮影イベント同期差HOLD：{index+1}件目のキルが"
            f"実測{seen:.3f}秒／期待{expected:.3f}秒"
            f"（差{deltas[index]:+.3f}秒）。{why}",deltas)
    if correction>EVENT_SYNC_TOLERANCE:
        progress(
            "撮影イベント同期差を補正して使います：実測ずれ"
            + "／".join(f"{delta:+.3f}秒" for delta in deltas)
            + f"、補正量{correction:.3f}秒（頭を切り取って合わせます）、"
            f"補正後の残りずれ最大{residual_max:.3f}秒")
    wav=raw.with_suffix(".wav")
    if take.audio_path is None or Path(take.audio_path).resolve()!=wav.resolve() or not wav.is_file():
        raise PlanError("LoL専用WAV未取得")
    off=number(take.audio_offset,"native audio offset")
    with wave.open(str(wav),"rb") as reader:
        audio_seconds=reader.getnframes()/reader.getframerate()
        rate=reader.getframerate()
        if reader.getnchannels()<1 or reader.getsampwidth()<1:raise PlanError("ネイティブWAV不正")
        if not 0<=off<=3 or audio_seconds<off+d-.10:raise PlanError("LoL専用音声の収録時間不足")
    # fix48: duplicate-frame content QA (frame count alone passed
    # 1610's 35-46% duplicates).  Measured over the planned window
    # after head-seek correction; caller retakes once over 5%.
    from .camera_diagnostics import (measure_dark_frames,
                                     measure_duplicate_ratio)
    duplicate_qa=measure_duplicate_ratio(
        raw,ffmpeg,start_frame=int(round(correction*FPS)),
        frame_count=n)
    # fix59 E: dark/buried-frame gate over the same planned
    # window; caller retakes once with safer params.
    dark_qa=measure_dark_frames(
        raw,ffmpeg,start_seconds=correction,
        duration_seconds=n/FPS)
    # fix62: flicker gate on conventional takes too -- the
    # fallback must be verified, not assumed clean.
    from .camera_diagnostics import measure_frame_flicker
    flicker_qa=measure_frame_flicker(
        raw,ffmpeg,frame_count=n,
        start_frame=int(round(correction*FPS)))
    if not flicker_qa:
        raise PlanError(
            "従来撮影チラつき検査が測れなかったため"
            "このテイクは採用しません")
    if flicker_qa.get("flicker"):
        raise PlanError(
            "従来撮影チラつき検出（カメラ跳ね）"
            f"diff1中央値{flicker_qa.get('diff1_median')}／"
            f"跳ねフレーム率{flicker_qa.get('jump_frame_ratio')}")
    # Decode raw picture before accepting it as an input to the renderer.
    media.call([ffmpeg,"-hide_banner","-v","error","-xerror","-nostdin","-protocol_whitelist","file,pipe",
                "-i",raw,"-map","0:v:0","-an","-f","null","-"],timeout=1200)
    return {"status":"PASS_CAPTURE_MEASUREMENT_ONLY","frames":frames,"fps":fps,
            "expected_frames":n,"event_offset_seconds":deltas,
            "event_sync_correction_seconds":round(correction,6),
            "event_sync_residual_max_seconds":round(residual_max,6),
            "event_sync_corrected":correction>EVENT_SYNC_TOLERANCE,
            "take_duration_seconds":round(measured,6),
            "expected_duration_seconds":round(d,6),
            "duration_overhead_seconds":round(measured-d,6),
            "native_audio_seconds":audio_seconds,
            "native_audio_rate":rate,"native_audio_offset":off,
            "native_audio":"REQUIRED_AND_PRESENT_NOT_VISUALLY_VERIFIED",
            "visual_subject_qa":"NOT_RUN",
            # Camera smoothness diagnostics (Aimin 2026-12-12):
            # whatever the filming backend measured, carried into
            # the manifest QA and the diagnostics JSON.
            "camera_diagnostics":_take_camera_diagnostics(take),
            "duplicate_qa":duplicate_qa,
            "dark_qa":dark_qa,
            "flicker_qa":flicker_qa}


@dataclass(frozen=True)
class Backend:
    api: object
    source_factory: object
    scan: object
    players: object
    record: object
    audio_factory: object


def _restore_audio_helper(helper):
    """Restore a missing lol_audio_helper.exe from its bundled .b64.

    The helper binary cannot travel through the text-only push tool,
    so the repository carries tools/bin/lol_audio_helper.exe.b64
    (base64 with ``# size:`` / ``# sha256:`` header lines).  When the
    helper itself is missing and the bundle is present, decode it,
    verify size and SHA-256, and install it atomically (tmp file in
    the same directory + os.replace).  An existing helper is never
    overwritten.  Returns True when the helper exists afterwards and
    False when there is no bundle to restore from; a corrupt bundle
    or a failed write raises PlanError with a Japanese explanation
    instead of proceeding to filming with a broken helper.
    """
    helper=Path(helper)
    if helper.is_file():return True
    bundle=helper.parent/(helper.name+".b64")
    if not bundle.is_file():return False
    try:
        text=bundle.read_text(encoding="ascii")
    except (OSError,UnicodeDecodeError) as exc:
        raise PlanError(f"音声ヘルパーの復元用ファイルを読めません: {bundle}") from exc
    size_match=re.search(r"^#\s*size:\s*(\d+)\s*$",text,re.M)
    sha_match=re.search(r"^#\s*sha256:\s*([0-9a-fA-F]{64})\s*$",text,re.M)
    if size_match is None or sha_match is None:
        raise PlanError("音声ヘルパーの復元用ファイルにサイズ/SHA-256の記録がありません")
    payload="".join(line.strip() for line in text.splitlines()
                    if line.strip() and not line.lstrip().startswith("#"))
    try:
        data=base64.b64decode(payload,validate=True)
    except ValueError as exc:
        raise PlanError("音声ヘルパーの復元用ファイルが壊れています（base64を解読できません）") from exc
    if len(data)!=int(size_match.group(1)):
        raise PlanError("音声ヘルパーの復元に失敗しました"
                        f"（サイズ不一致: 記録{size_match.group(1)}バイト／実際{len(data)}バイト）")
    if hashlib.sha256(data).hexdigest()!=sha_match.group(1).lower():
        raise PlanError("音声ヘルパーの復元に失敗しました（SHA-256不一致）")
    tmp=None
    try:
        helper.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(dir=helper.parent,
                                prefix=helper.name+".",suffix=".tmp")
        with os.fdopen(fd,"wb") as f:
            f.write(data);f.flush();os.fsync(f.fileno())
        if helper.is_file():
            # Someone restored it meanwhile; never overwrite.
            os.unlink(tmp);tmp=None
        else:
            os.replace(tmp,helper);tmp=None
    except OSError as exc:
        raise PlanError(f"音声ヘルパーを復元できませんでした: {helper}") from exc
    finally:
        if tmp is not None:
            try:os.unlink(tmp)
            except OSError:pass
    return helper.is_file()


def windows_backend(require_capture=True):
    if sys.platform!="win32":raise PlanError("Windows + LoL実リプレイのみ撮影できます")
    from core.audio import PreferredGameAudio
    from core.capture import WGCWindowSource, find_lol_hwnd
    from core.jobs import record_one_clip
    from core.players import parse_players
    from core.replay_api import ReplayAPI
    from core.scanner import scan_kills
    if find_lol_hwnd() is None:raise PlanError("LoLリプレイのウィンドウがありません")
    if require_capture and not PreferredGameAudio._helper_path().is_file():
        # The binary is not in the repository; restore it from the
        # bundled base64 (verified by size/SHA-256) before filming.
        _restore_audio_helper(PreferredGameAudio._helper_path())
    if require_capture and not PreferredGameAudio._helper_path().is_file():
        raise PlanError("LoL専用音声ヘルパーがありません（復元用ファイルも見つかりません）")
    return Backend(ReplayAPI(),WGCWindowSource,scan_kills,parse_players,record_one_clip,PreferredGameAudio)



_ZERO_OFFSET={"x":0.0,"y":0.0,"z":0.0}


def _vec3_or_none(value):
    if not isinstance(value,dict):
        return None
    try:
        return tuple(number(value[k],"camera vector") for k in ("x","y","z"))
    except Exception:
        return None


def _attach_for_sampling(api,player,attempts=3,interval=.25):
    # fix48: player may be the victim; same fps-attach read.
    """Attach fps camera to the target for trajectory sampling.

    With cameraMode=fps, cameraAttached and selectionOffset=0 the
    reported cameraPosition is the target position itself, which
    is what sample_target_trajectory estimates as
    cameraPosition - selectionOffset.  Sampling from the manual
    top camera instead (offset 0 there means the default top
    offset, not the target) both skews the trajectory and leaves
    the camera state the filming baseline then misreads
    (PC 2026-12-12).  Returns the top-minus-fps camera delta as
    the plan's initial offset (same baseline the conventional
    rig derives its heading from), or None.  Raises RuntimeError
    when the attached state cannot be verified; the caller then
    falls back to conventional filming.
    """
    selection=_target_selection_name(player)
    if not selection:
        raise RuntimeError("対象のカメラ追従名を決められませんでした")
    aliases=_player_aliases(player)
    top=api.render()
    top_pos=_vec3_or_none(top.get("cameraPosition")) \
        if isinstance(top,dict) else None
    state=None
    for attempt in range(max(1,attempts)):
        api.set_render(selectionName=selection,cameraMode="fps",
                       cameraAttached=True,
                       selectionOffset=dict(_ZERO_OFFSET))
        if interval>0:
            time.sleep(interval)
        state=api.render()
        offset=_vec3_or_none(state.get("selectionOffset")) \
            if isinstance(state,dict) else None
        if (isinstance(state,dict)
                and state.get("cameraMode")=="fps"
                and state.get("cameraAttached") is True
                and isinstance(state.get("selectionName"),str)
                and norm(state["selectionName"]) in aliases
                and offset is not None
                and math.sqrt(sum(v*v for v in offset))<=1.0
                and _vec3_or_none(state.get("cameraPosition")) is not None):
            break
    else:
        raise RuntimeError(
            "対象軌道サンプリング用のカメラ追従を確認できませんでした"
            f"（cameraMode={state.get('cameraMode') if isinstance(state,dict) else state}"
            f"／selectionName={state.get('selectionName') if isinstance(state,dict) else '-'}"
            f"／selectionOffset={state.get('selectionOffset') if isinstance(state,dict) else '-'}）")
    fps_pos=_vec3_or_none(state.get("cameraPosition"))
    if top_pos is not None and fps_pos is not None:
        return tuple(c-p for c,p in zip(top_pos,fps_pos))
    return None


def _restore_manual_camera(api,player,progress=lambda s:None):
    """Back to paused manual top camera following the target.

    The filming backend acquires its baseline from this state;
    leaving the fps sampling attach (or a live sequence) in place
    made that acquisition fail on PC (2026-12-12).  Best effort:
    the backend re-attaches top itself, so a restore failure is
    logged, never fatal.
    """
    selection=_target_selection_name(player)
    if not selection:
        return
    try:
        api.set_playback(paused=True,speed=1.)
        api.set_render(selectionName=selection,cameraMode="top",
                       cameraAttached=True,
                       selectionOffset=dict(_ZERO_OFFSET))
    except Exception as exc:
        progress(f"手動カメラへの復帰に失敗しました（{exc}）。"
                 "撮影本体の基準取得に任せます")


def _victim_player(players,victim_name):
    """Roster player for a kill victim name, or None (fix48)."""
    want=norm(victim_name or "")
    if not want or not players:
        return None
    matches=[p for p in players if want in _player_aliases(p)]
    return matches[0] if len(matches)==1 else None


def _kill_event_position(kill):
    """Victim coordinates carried on a kill event, or None.

    Current event records carry no champion coordinates, so
    this normally returns None; if a future scan adds a
    position (tuple/dict or x/y/z attrs) the victim framing
    falls back to a static track at those coordinates when
    live trajectory sampling fails (fix59)."""
    for attr in ("victim_position","position","coordinates"):
        value=getattr(kill,attr,None)
        if isinstance(value,dict):
            value=(value.get("x"),value.get("y"),value.get("z"))
        if isinstance(value,(list,tuple)) and len(value)==3:
            try:
                xyz=tuple(float(v) for v in value)
            except (TypeError,ValueError):
                continue
            if all(math.isfinite(v) for v in xyz):
                return xyz
    xyz=tuple(getattr(kill,axis,None) for axis in ("x","y","z"))
    if all(isinstance(v,(int,float)) and not isinstance(v,bool)
           and math.isfinite(v) for v in xyz):
        return tuple(float(v) for v in xyz)
    return None


def _build_take_sequence(api,player,tpl,req,stop,progress,
                         trajectory_cache=None,finale=False,
                         players=None,kill_distance_floor=None,
                         elevation_bonus_deg=0.0):
    """Sample trajectory and build sequence keyframes (fix51).

    Shared by the conventional sequence filming and the
    game-side recording path, so both use identical camera
    work.  Raises on failure; callers decide the fallback.
    Returns (sequence, info_partial)."""
    from .sequence_capture import (
        CAMERA_CURVE_PRESETS,
        SEQUENCE_UNVERIFIED_NOTE_JA,
        build_sequence_keyframes, choose_camera_curve_preset,
        keyframe_smoothness, make_camera_plan,
        sample_target_trajectory,
        victim_framing_stats, KILL_DISTANCE_FLOOR,
        MIN_ELEVATION_DEG, NARROW_FOV_DEG)
    victim_fallback=None
    cache_key=(req.shot_id,round(req.start,6),round(req.end,6))
    cached=(trajectory_cache or {}).get(cache_key)
    trajectory_shared=cached is not None
    if cached is not None:
        samples,initial_offset,victim_tracks=cached
        progress(f"{req.shot_id}：対象の軌道は撮影済みテイクと"
                 "共有します（再サンプリングしません）")
        # Hand the backend the manual top camera its
        # baseline acquisition expects, as after sampling.
        _restore_manual_camera(api,player,progress)
        plan=make_camera_plan(tpl,player,list(req.kills),req.start,
                              req.end,initial_offset=initial_offset)
    else:
        progress(f"{req.shot_id}：キーフレーム撮影のため対象の軌道を"
                 "事前に読み取ります（2パス撮影）")
        try:
            initial_offset=_attach_for_sampling(api,player)
            plan=make_camera_plan(tpl,player,list(req.kills),
                                  req.start,req.end,
                                  initial_offset=initial_offset)
            samples=sample_target_trajectory(
                api,req.start,req.end,stop=stop,progress=progress)
            # fix48: sample each victim around their kill so
            # the camera can ease to the midpoint.  Failure
            # only loses victim framing, never filming.
            victim_tracks=[]
            seen_victims=set()
            for kill in req.kills:
                victim_name=getattr(kill,"victim","")
                if getattr(kill,"role",None)=="death":
                    continue
                if norm(victim_name) in seen_victims:
                    continue
                seen_victims.add(norm(victim_name))
                vplayer=_victim_player(players,victim_name)
                if vplayer is None:
                    # fix59: event-coordinate fallback, else
                    # widen so the pair is likelier in frame.
                    pos=_kill_event_position(kill)
                    if pos is not None:
                        lo=max(req.start,float(kill.time)-2.0)
                        hi=min(req.end,float(kill.time)+2.5)
                        victim_tracks.append(
                            (float(kill.time),
                             [(lo,pos),(hi,pos)]))
                        victim_fallback="event_coordinates"
                    else:
                        victim_fallback="widen_distance"
                    progress(f"{req.shot_id}：被害者"
                             f"（{victim_name}）の位置を読めないため"
                             "対象中心カメラで撮影します")
                    continue
                try:
                    _attach_for_sampling(api,vplayer)
                    lo=max(req.start,float(kill.time)-2.0)
                    hi=min(req.end,float(kill.time)+2.5)
                    track=sample_target_trajectory(
                        api,lo,hi,stop=stop,
                        progress=lambda *_:None)
                    victim_tracks.append((float(kill.time),track))
                    progress(f"{req.shot_id}：被害者"
                             f"（{victim_name}）の位置を読みました。"
                             "キル前後は2人の中点を映します")
                except Exception as exc:
                    if str(exc)=="CANCELLED_NO_RETRY" or (
                            stop is not None and stop.is_set()):
                        raise
                    pos=_kill_event_position(kill)
                    if pos is not None:
                        lo=max(req.start,float(kill.time)-2.0)
                        hi=min(req.end,float(kill.time)+2.5)
                        victim_tracks.append(
                            (float(kill.time),
                             [(lo,pos),(hi,pos)]))
                        victim_fallback="event_coordinates"
                    else:
                        victim_fallback="widen_distance"
                    progress(f"{req.shot_id}：被害者位置の読み取りに"
                             f"失敗（{exc}）。対象中心で撮影します")
        finally:
            # Whatever happened, hand the backend the manual top
            # camera its baseline acquisition expects.
            _restore_manual_camera(api,player,progress)
        if trajectory_cache is not None:
            trajectory_cache[cache_key]=(samples,initial_offset,
                                         victim_tracks)
    # fix41: camera curve preset auto-judged per shot
    # (finale=linger/余韻長め, multi-kill=push_in/寄り強め,
    # otherwise standard=従来パラメータ).  Tier/energy are
    # not carried on the capture request, so the live path
    # judges from finale + kill count only.
    curve_preset=choose_camera_curve_preset(
        finale=finale,kill_count=len(req.kills))
    framing=victim_framing_stats(samples,victim_tracks)
    # Foreground floor only for normal-height takes; an
    # explicit low-angle take keeps its low elevation.
    min_elev=(MIN_ELEVATION_DEG
              if float(getattr(tpl,"third_elev",38.) or 38.)>=30.
              else None)
    # fix59 E dark retake: raise the floor by the safer bonus
    # even for a low-angle take (it just proved it can bury).
    if elevation_bonus_deg:
        min_elev=(min_elev if min_elev is not None
                  else MIN_ELEVATION_DEG)+float(elevation_bonus_deg)
    # fix59 A2: kill-time distance floor (720 normal, 700 for
    # replay-only entries, passed by the capture loop).
    floor=(KILL_DISTANCE_FLOOR if kill_distance_floor is None
           else kill_distance_floor)
    # fix59 victim-sampling fallback: no victim track and no
    # event coordinates -> pull back and raise the floor so
    # killer+victim are likelier both in frame.
    distance_scale=1.0
    if victim_fallback=="widen_distance" and not victim_tracks:
        distance_scale=1.25
        if min_elev is not None:
            min_elev=max(min_elev,44.0)
    distance_diag={}
    sequence=build_sequence_keyframes(
        samples,plan,req.start,req.end,preset=curve_preset,
        victim_tracks=victim_tracks or None,
        min_elevation_deg=min_elev,
        kill_times=[float(k.time) for k in req.kills
                    if getattr(k,"role",None)=="kill"] or None,
        diagnostics=distance_diag,
        kill_distance_floor=floor,
        narrow_fov_deg=NARROW_FOV_DEG,
        distance_scale=distance_scale)
    if distance_diag.get("qa_failed"):
        progress(f"警告：{req.shot_id}カメラQAゲート不合格"
                 f"（違反{distance_diag['qa_gate']['violation_count']}件、"
                 "再解決済み・診断に記録）。撮影は続行します")
    progress(f"{req.shot_id}：キーフレームを準備しました"
             f"（位置{len(sequence.get('cameraPosition') or [])}点、"
             f"カメラ曲線："
             f"{CAMERA_CURVE_PRESETS[curve_preset]['label_ja']}、"
             "撮影開始時に送信します）。"
             f"{SEQUENCE_UNVERIFIED_NOTE_JA}")
    info={"unverified":True,
          "note_ja":SEQUENCE_UNVERIFIED_NOTE_JA,
          "trajectory_samples":len(samples),
          "position_keyframes":
              len(sequence.get("cameraPosition") or []),
          "rotation_keyframes":
              len(sequence.get("cameraRotation") or []),
          "keyframe_smoothness":keyframe_smoothness(sequence),
          "camera_curve_preset":curve_preset,
          "trajectory_shared":trajectory_shared,
          "victim_framing":framing,
          "min_elevation_deg":min_elev,
          "kill_distance_floor":floor,
          "narrow_fov_deg":NARROW_FOV_DEG,
          "victim_sampling_fallback":victim_fallback,
          "elevation_bonus_deg":float(elevation_bonus_deg or 0.0),
          "effective_distance":distance_diag}
    return sequence,info


def _record_with_sequence(api,backend,source,player,tpl,req,raw,stop,
                          progress,trajectory_cache=None,finale=False,
                          players=None,kill_distance_floor=None,
                          elevation_bonus_deg=0.0):
    """Film one shot, preferring keyframe (sequence) camera.

    Sampling/keyframe building is shared with the game-side
    recording path (_build_take_sequence).  Filming goes
    through a proxy that POSTs the sequence only when the
    director's first pose write arrives while playing and
    drops later pose writes -- interpolation happens
    game-side.  Any failure falls back to conventional
    per-frame filming; production never stops for this.
    Returns (take, sequence_info)."""
    from .sequence_capture import (
        SEQUENCE_UNVERIFIED_NOTE_JA, SequenceApiProxy,
        clear_sequence, sequence_enabled)
    if not sequence_enabled():
        # Conventional camera cannot aim at the midpoint; widen
        # so killer+victim are likelier both in frame (fix48).
        if any(getattr(k,"role",None)=="kill" for k in req.kills):
            tpl.third_dist=max(float(getattr(tpl,"third_dist",1080.)),1250.)
            tpl.third_elev=max(float(getattr(tpl,"third_elev",38.)),44.)
        take=backend.record(api,source,player,tpl,req.start,req.end,
                            list(req.kills),raw,stop,progress,
                            backend.audio_factory)
        return take,{"mode":"conventional","reason":"disabled_by_env",
                     "unverified":False}
    sequence_info={}
    try:
        sequence,info=_build_take_sequence(
            api,player,tpl,req,stop,progress,
            trajectory_cache=trajectory_cache,finale=finale,
            players=players,
            kill_distance_floor=kill_distance_floor,
            elevation_bonus_deg=elevation_bonus_deg)
        proxy=SequenceApiProxy(api,sequence)
        try:
            take=backend.record(proxy,source,player,tpl,req.start,
                                req.end,list(req.kills),raw,stop,
                                progress,backend.audio_factory)
        finally:
            try:
                clear_sequence(api)
            except Exception:
                pass
        sequence_info={"mode":"sequence",**info,
                       "suppressed_pose_writes":proxy.suppressed_writes,
                       "sequence_posts":proxy.sequence_posts}
        return take,sequence_info
    except Exception as exc:
        if str(exc)=="CANCELLED_NO_RETRY" or (
                stop is not None and stop.is_set()):
            raise
        try:
            clear_sequence(api)
        except Exception:
            pass
        _restore_manual_camera(api,player,progress)
        for partial in (raw,raw.with_suffix(".wav")):
            try:
                partial.unlink()
            except FileNotFoundError:
                pass
        if any(getattr(k,"role",None)=="kill" for k in req.kills):
            tpl.third_dist=max(float(getattr(tpl,"third_dist",1080.)),1250.)
            tpl.third_elev=max(float(getattr(tpl,"third_elev",38.)),44.)
        progress(f"{req.shot_id}：キーフレーム撮影が使えなかったため"
                 f"従来方式で撮影します（理由：{exc}）")
        take=backend.record(api,source,player,tpl,req.start,req.end,
                            list(req.kills),raw,stop,progress,
                            backend.audio_factory)
        return take,{"mode":"conventional_fallback","unverified":True,
                     "note_ja":SEQUENCE_UNVERIFIED_NOTE_JA,
                     "reason":str(exc)}


def _write_game_take_wav(wav,seconds,ffmpeg,recording,sync,
                         match_start,progress):
    """Audio WAV for a game-recorded take (fix51).

    Game-side recording has no audio.  First choice: extract
    the dor.gg recording audio at the sync-mapped position, so
    the replay-only version keeps game sound (gated later).
    Any failure writes silence instead and says so in the
    returned record -- never a silent substitution."""
    seconds=max(0.1,float(seconds))
    if recording and sync is not None:
        try:
            video_start=sync.to_video(match_start)
            media.call([ffmpeg,"-hide_banner","-v","error","-nostdin",
                        "-protocol_whitelist","file,pipe",
                        "-ss",f"{video_start:.6f}","-i",str(recording),
                        "-t",f"{seconds:.6f}","-vn","-ac","2",
                        "-ar","48000","-c:a","pcm_s16le",str(wav)],
                       timeout=300)
            with wave.open(str(wav),"rb") as reader:
                got=reader.getnframes()/reader.getframerate()
            if got>=seconds-0.10:
                return {"source":"recording_extract",
                        "seconds":round(got,6),
                        "video_start_seconds":round(video_start,6)}
            raise PlanError(f"録画音声が短すぎます（{got:.2f}秒）")
        except Exception as exc:
            progress(f"ゲーム側録画の音声：録画音声を切り出せなかった"
                     f"ため無音で補います（理由：{exc}）")
            reason=str(exc)
        else:
            reason=""
    else:
        reason="録画素材または同期情報がありません"
    rate=48000
    frames=int(round(seconds*rate))
    with wave.open(str(wav),"wb") as writer:
        writer.setnchannels(2);writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"\x00\x00\x00\x00"*frames)
    return {"source":"silence","seconds":round(frames/rate,6),
            "reason":reason}


def _validate_game_take(raw,req,ffmpeg,ffprobe,probe_evidence,
                        audio_info,progress):
    """QA info for a converted game-recorded take (fix51).

    Mirrors validate_take's info shape so the renderer and
    diagnostics treat both paths alike.  Event offsets are
    planned zeros: enforceFrameRate output is frame-stepped
    from startTime by construction, but that is unverified on
    the real machine and recorded as such -- the probe of the
    actual file (frames/fps/duration) is the measured gate."""
    n=req.expected_frames
    d=n/FPS
    prob=media.probe(raw,ffprobe,count=True);v=media.stream(prob,"video")
    try:frames=int(v["nb_read_frames"]);fps=float(Fraction(v["avg_frame_rate"]))
    except (KeyError,ValueError,ZeroDivisionError) as exc:
        raise PlanError("ゲーム側録画のフレーム計測なし") from exc
    if not (n-12<=frames<=n+take_frame_allowance(n)
            and abs(fps-60)<.03 and v.get("codec_name")=="h264"):
        raise PlanError(
            f"ゲーム側録画フレーム数/速度HOLD：実測{frames}フレーム／"
            f"期待{n}フレーム前後、{fps:.3f}fps（期待60fps）、"
            f"コーデック{v.get('codec_name')}（期待h264）")
    from .camera_diagnostics import (measure_dark_frames,
                                     measure_duplicate_ratio)
    duplicate_qa=measure_duplicate_ratio(
        raw,ffmpeg,start_frame=0,frame_count=min(n,frames))
    # fix59 E: dark/buried-frame gate on the converted take.
    dark_qa=measure_dark_frames(
        raw,ffmpeg,start_seconds=0.0,
        duration_seconds=min(n,frames)/FPS)
    # fix61: alternating-camera flicker gate.  A flickering
    # take is rejected so the caller falls back to
    # conventional filming instead of shipping チラチラ.
    from .camera_diagnostics import measure_frame_flicker
    flicker_qa=measure_frame_flicker(
        raw,ffmpeg,frame_count=min(n,frames))
    if not flicker_qa:
        raise PlanError(
            "ゲーム側録画チラつき検査が測れなかったため"
            "このテイクは採用しません（従来撮影へ）")
    if flicker_qa.get("flicker"):
        raise PlanError(
            "ゲーム側録画チラつき検出（カメラ跳ね）"
            f"diff1中央値{flicker_qa.get('diff1_median')}／"
            f"diff2中央値{flicker_qa.get('diff2_median')}／"
            f"跳ねフレーム率{flicker_qa.get('jump_frame_ratio')}")
    media.call([ffmpeg,"-hide_banner","-v","error","-xerror","-nostdin",
                "-protocol_whitelist","file,pipe",
                "-i",raw,"-map","0:v:0","-an","-f","null","-"],
               timeout=1200)
    wav=raw.with_suffix(".wav")
    with wave.open(str(wav),"rb") as reader:
        audio_seconds=reader.getnframes()/reader.getframerate()
        rate=reader.getframerate()
    # fix56: duplicate-frame quality target <0.5% recorded
    # in QA (target + measured verdict, not a hard gate).
    from .game_recording import (DUPLICATE_TARGET_RATIO,
                                 score_game_recording_take)
    dup_ratio=(duplicate_qa or {}).get("duplicate_ratio")
    # fix56 self-scorer: measured gate + verdict in QA.
    self_score=score_game_recording_take(
        frames=frames,expected_frames=n,fps=fps,
        duplicate_ratio=dup_ratio,
        width=v.get("width"),height=v.get("height"),
        duration=frames/FPS,expected_seconds=d,
        audio_seconds=audio_seconds,
        retime_applied=bool((probe_evidence or {}).get(
            "retime_required")) if isinstance(
                probe_evidence,dict) else False)
    kill_frames=[int(round((float(k.time)-float(req.start))*FPS))
                 for k in req.kills]
    if isinstance(duplicate_qa,dict):
        duplicate_qa=dict(duplicate_qa)
        duplicate_qa["duplicate_target_ratio"]=DUPLICATE_TARGET_RATIO
        duplicate_qa["duplicate_within_target"]=(
            dup_ratio is not None
            and dup_ratio<DUPLICATE_TARGET_RATIO)
    return {"status":"PASS_GAME_RECORDING_MEASUREMENT_ONLY",
            "frames":frames,"fps":fps,"expected_frames":n,
            "event_offset_seconds":[0.0]*len(req.kills),
            "event_sync_correction_seconds":0.0,
            "event_sync_residual_max_seconds":0.0,
            "event_sync_corrected":False,
            "event_sync_basis":"planned_frame_stepped_unverified",
            "take_duration_seconds":round(frames/FPS,6),
            "expected_duration_seconds":round(d,6),
            "duration_overhead_seconds":round(frames/FPS-d,6),
            "native_audio_seconds":audio_seconds,
            "native_audio_rate":rate,"native_audio_offset":0.0,
            "native_audio":"GAME_RECORDING_NO_AUDIO_FALLBACK",
            "audio_fallback":audio_info,
            "visual_subject_qa":"NOT_RUN",
            "camera_diagnostics":None,
            "duplicate_qa":duplicate_qa,
            "dark_qa":dark_qa,
            "flicker_qa":flicker_qa,
            "duplicate_target_ratio":DUPLICATE_TARGET_RATIO,
            "duplicate_within_target":(
                dup_ratio is not None
                and dup_ratio<DUPLICATE_TARGET_RATIO),
            "self_score":self_score,
            "kill_frames_in_take":kill_frames,
            "game_recording_probe":probe_evidence}


def _record_game_side(api,player,tpl,req,raw,stop,progress,
                      ffmpeg,ffprobe,trajectory_cache=None,
                      finale=False,players=None,recording=None,
                      sync=None,kill_distance_floor=None,
                      elevation_bonus_deg=0.0):
    """Film one take game-side (lolnam方式, fix51 primary).

    Sequence keyframes (same camera work as conventional
    sequence filming) are POSTed, then /replay/recording
    records frame-stepped at 1920x1080/60.  The webm is
    probed and converted to the renderer's MP4 shape; audio
    WAV comes from the dor recording extract or silence.
    Raises on any failure -- the caller falls back to the
    conventional take and records the reason.  State
    (sequence, recording, manual camera) is always restored.
    Returns the validate info dict."""
    from .game_recording import (classify_game_recording_failure,
                                 convert_game_recording,
                                 preserve_failed_webm,
                                 probe_game_recording,
                                 record_game_take)
    from .sequence_capture import (clear_sequence, post_sequence,
                                   sequence_enabled)
    if not sequence_enabled():
        raise PlanError(
            "キーフレーム撮影が無効なためゲーム側録画の"
            "カメラが成立しません")
    sequence,seq_info=_build_take_sequence(
        api,player,tpl,req,stop,progress,
        trajectory_cache=trajectory_cache,finale=finale,
        players=players,kill_distance_floor=kill_distance_floor,
        elevation_bonus_deg=elevation_bonus_deg)
    webm=raw.with_name(raw.stem+"-game.webm")
    for partial in (webm,raw,raw.with_suffix(".wav")):
        try:partial.unlink()
        except FileNotFoundError:pass
    diag=None;evidence=None;expected=req.expected_frames/FPS
    try:
        try:
            # fix61: detach the manual follow camera before
            # sequence recording.  1620 frames alternated
            # between two cameras every frame (luma 85/29,
            # diff median >50): the attached top camera and
            # the sequence were fighting per frame.
            try:
                api.set_render(cameraAttached=False)
            except Exception:
                pass
            post_sequence(api,sequence)
            diag=record_game_take(api,str(webm),req.start,req.end,  # fix53: Path rejected every take
                                  stop=stop,progress=progress)
        finally:
            try:
                clear_sequence(api)
            except Exception:
                pass
            _restore_manual_camera(api,player,progress)
        _cancel(stop)
        evidence=probe_game_recording(
            webm,ffprobe,expected_seconds=expected)
        # fix56: retime rescue only when probe measured
        # frames-within-2% + stretched duration.
        retime=bool(evidence.get("retime_required"))
        convert_game_recording(
            ffmpeg,webm,raw,
            **({"retime":True} if retime else {}))
        audio_info=_write_game_take_wav(
            raw.with_suffix(".wav"),expected,ffmpeg,recording,sync,
            req.start,progress)
        info=_validate_game_take(raw,req,ffmpeg,ffprobe,evidence,
                                 audio_info,progress)
    except Exception as exc:
        # fix56: never discard evidence.  Keep one failed
        # webm (*-game-failed.webm, never overwritten) and
        # attach probe + completion diagnostics to the
        # exception so the fallback record carries them.
        failed_diag=dict(diag or {})
        exc_diag=getattr(exc,"diagnostics",None)
        if isinstance(exc_diag,dict):
            for key,value in exc_diag.items():
                failed_diag.setdefault(key,value)
        probe_evidence=evidence or getattr(exc,"evidence",None)
        if not probe_evidence and isinstance(exc_diag,dict):
            probe_evidence=exc_diag.get("probe")
        if probe_evidence:
            failed_diag["probe"]=probe_evidence
            from .game_recording import score_game_recording_take
            failed_diag["self_score"]=score_game_recording_take(
                frames=probe_evidence.get("frames"),
                expected_frames=probe_evidence.get(
                    "expected_frames"),
                fps=probe_evidence.get("fps"),
                width=probe_evidence.get("width"),
                height=probe_evidence.get("height"),
                duration=probe_evidence.get("duration"),
                expected_seconds=probe_evidence.get(
                    "expected_seconds"))
        for key in ("wait_seconds","completion_basis",
                    "output_bytes"):
            failed_diag.setdefault(
                key,"" if key=="completion_basis" else 0)
        failed_webm=preserve_failed_webm(webm)
        failed_diag.update(
            status="failed",reason=str(exc),
            failure_category=classify_game_recording_failure(exc),
            expected_seconds=expected,
            expected_frames=req.expected_frames,
            failed_webm=failed_webm)
        exc.game_recording_diagnostics=failed_diag
        raise
    info["sequence_camera"]={"mode":"game_recording",**seq_info}
    diag=dict(diag or {})
    for key in ("wait_seconds","completion_basis","output_bytes"):
        diag.setdefault(key,"" if key=="completion_basis" else 0)
    diag.update(status="used",probe=evidence,
                retime_applied=bool(evidence.get("retime_required")),
                duplicate_target_ratio=info.get(
                    "duplicate_target_ratio"),
                duplicate_within_target=info.get(
                    "duplicate_within_target"),
                duplicate_ratio=(info.get("duplicate_qa") or {}).get(
                    "duplicate_ratio"),
                self_score=info.get("self_score"),
                kill_frames_in_take=info.get("kill_frames_in_take"),
                audio_fallback=audio_info.get("source"))
    info["game_recording"]=diag
    try:
        webm.unlink()
    except OSError:
        pass
    dup=(info.get("duplicate_qa") or {}).get("duplicate_ratio")
    if evidence.get("retime_required"):
        progress(f"{req.shot_id}：ゲーム側録画の長さが伸びていましたが"
                 f"フレーム数が合っていたため60fpsへ詰め直して"
                 f"使います（実測{evidence.get('duration')}秒/"
                 f"{evidence.get('frames')}フレーム、"
                 f"期待{expected:.2f}秒）")
    progress(f"{req.shot_id}：ゲーム側録画で撮影しました"
             f"（{evidence['frames']}フレーム、"
             f"重複フレーム{dup:.0%}）" if dup is not None else
             f"{req.shot_id}：ゲーム側録画で撮影しました")
    return info


def _record_game_side_scored(api,player,tpl,req,raw,stop,progress,
                             ffmpeg,ffprobe,trajectory_cache=None,
                             finale=False,players=None,recording=None,
                             sync=None,breaker=None,
                             regen_state=None,
                             kill_distance_floor=None,
                             elevation_bonus_deg=0.0):
    """Game-side take + bounded self-score regeneration.

    fix56 (Claude perfect-10 self-scorer, safety-scoped): if
    the measured self-score fails only on duplicate frames
    (>=0.5%), retake this shot game-side at most ONCE, at
    most 3 regenerations per session, never while the
    circuit breaker is open, and always keep the better of
    the two takes (first take is backed up and restored if
    the retake is worse or fails).  No unbounded loop, no
    systematic-failure retry: probe failures still go
    straight to the breaker/fallback path."""
    kwargs=dict(trajectory_cache=trajectory_cache,finale=finale,
                players=players,recording=recording,sync=sync,
                kill_distance_floor=kill_distance_floor,
                elevation_bonus_deg=elevation_bonus_deg)
    info=_record_game_side(api,player,tpl,req,raw,stop,progress,
                           ffmpeg,ffprobe,**kwargs)
    score=info.get("self_score") or {}
    regen={"attempts":1,"kept_attempt":1,
           "first_score":score.get("score_out_of_10"),
           "regenerated":False}
    if isinstance(info.get("game_recording"),dict):
        info["game_recording"]["regeneration"]=regen
    if not score.get("regenerate_recommended"):
        return info
    if breaker is not None and breaker.open:
        regen["skipped_reason"]="circuit_breaker_open"
        return info
    if stop is not None and stop.is_set():
        regen["skipped_reason"]="cancelled"
        return info
    state=regen_state if isinstance(regen_state,dict) else {}
    if int(state.get("regenerations",0))>=int(state.get("max",3)):
        regen["skipped_reason"]="session_regeneration_cap"
        return info
    state["regenerations"]=int(state.get("regenerations",0))+1
    if isinstance(regen_state,dict):
        regen_state.update(state)
    backup=raw.with_name(raw.stem+"-game-attempt1.mp4")
    backup_wav=backup.with_suffix(".wav")
    for src,dst in ((raw,backup),
                    (raw.with_suffix(".wav"),backup_wav)):
        try:dst.unlink()
        except OSError:pass
        try:src.replace(dst)
        except OSError:pass
    progress(f"{req.shot_id}：ゲーム側録画の自己採点が"
             f"{score.get('score_out_of_10')}/10"
             f"（重複フレーム目標0.5%未満に未達）のため、"
             "このショットだけ1回撮り直します")
    try:
        info2=_record_game_side(api,player,tpl,req,raw,stop,
                                progress,ffmpeg,ffprobe,**kwargs)
    except Exception as exc:
        # Restore the first (usable) take; never lose it.
        for src,dst in ((backup,raw),
                        (backup_wav,raw.with_suffix(".wav"))):
            try:dst.unlink()
            except OSError:pass
            try:src.replace(dst)
            except OSError:pass
        regen.update(attempts=2,regenerated=True,kept_attempt=1,
                     second_failure=str(exc))
        if isinstance(info.get("game_recording"),dict):
            info["game_recording"]["regeneration"]=regen
        if str(exc)=="CANCELLED_NO_RETRY" or (
                stop is not None and stop.is_set()):
            raise
        progress(f"{req.shot_id}：撮り直しが使えなかったため"
                 f"最初のゲーム側録画を使います（理由：{exc}）")
        return info
    score2=info2.get("self_score") or {}
    regen.update(attempts=2,regenerated=True,
                 second_score=score2.get("score_out_of_10"))
    first_dup=(info.get("duplicate_qa") or {}).get(
        "duplicate_ratio")
    second_dup=(info2.get("duplicate_qa") or {}).get(
        "duplicate_ratio")
    better=(score2.get("score_out_of_10",0)
            >score.get("score_out_of_10",0) or (
                score2.get("score_out_of_10",0)
                ==score.get("score_out_of_10",0)
                and second_dup is not None
                and (first_dup is None or second_dup<first_dup)))
    if better:
        regen["kept_attempt"]=2
        for path in (backup,backup_wav):
            try:path.unlink()
            except OSError:pass
        if isinstance(info2.get("game_recording"),dict):
            info2["game_recording"]["regeneration"]=regen
        return info2
    regen["kept_attempt"]=1
    for src,dst in ((backup,raw),
                    (backup_wav,raw.with_suffix(".wav"))):
        try:dst.unlink()
        except OSError:pass
        try:src.replace(dst)
        except OSError:pass
    if isinstance(info.get("game_recording"),dict):
        info["game_recording"]["regeneration"]=regen
    return info


def capture_selection(plan,scope,shot_ids=None,handoff=None,film_all=False):
    """Per-shot filming decision shared by production and preview.

    ``film_all`` (fix60, multiangle+replayonly production): every
    filmable shot is 3D-filmed; direction angles stay on the
    finale+highlight only.  This was the 1511 cause: auto filmed
    only finale+highlight, so shot-001/003 leaked recording/HUD
    into multiangle.  ``auto`` otherwise films only finale and the single
    biggest highlight shot (most kills; earliest on a tie),
    among shots whose capture proposal is ready
    (WAIT_LIVE_EVIDENCE) and which have a cutaway range outside
    the protected kill moment.  Filming every shot put a short
    3D insert at both ends of every scene and the montage
    jerked at every switch (Aimin 2026-12-11); normal shots are
    recording-centred now and the 3D camera is reserved for the
    two moments that earn it.  Every other shot stays recording
    footage, with the reason recorded here so the GUI log and
    the manifest can explain it.  ``first``/``all`` keep their
    existing meaning: the shots are selected whether or not
    they are filmable, and capture_shots() still stops loudly
    when a selected shot cannot be filmed.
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
    # Auto highlight/finale choice needs filmability first, so
    # collect the per-shot facts, then decide selection.
    facts=[]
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
        elif not ranges and not film_all:
            reason=("切替区間なし（キル前後の保護区間を除くと"
                    "18フレーム以上の区間がありません）")
        # fix61: film_all (multiangle+replayonly) films the
        # whole shot in 3D, so no cutaway range is needed;
        # requiring one left shot-001 as recording/HUD in
        # multiangle (1620) while replayonly filmed it fine.
        else:
            reason=None
        filmable=reason is None
        facts.append((index,shot_id,filmable,reason,ranges))
    auto_roles={}
    if scope=="auto":
        filmable_idx=[i for i,_,f,_,_ in facts if f]
        if filmable_idx:
            finale_idx=len(shots)-1
            if finale_idx in filmable_idx:
                auto_roles[finale_idx]="finale"
            def kill_count(i):
                events=shots[i].get("events") or ()
                return sum(1 for e in events
                           if isinstance(e,dict) and e.get("role")=="kill")
            # Highlight: most kills among non-finale filmable
            # shots (earliest on a tie); if only the finale is
            # filmable it is also the highlight.
            pool=[i for i in filmable_idx if i!=finale_idx] or filmable_idx
            highlight_idx=max(pool,key=lambda i:(kill_count(i),-i))
            auto_roles.setdefault(highlight_idx,"highlight")
            if film_all:
                for i in filmable_idx:
                    auto_roles.setdefault(i,"all_3d")
            # fix50 (Aimin 2026-12-13): mixed version back.
            # Normal = recording main + 3D accent (finale +
            # highlight only, cutaway ranges); replay-only is
            # the all-3D version.  fix46 filming every shot
            # erased the actual-match replay version.
    selection=[]
    for index,shot_id,filmable,reason,ranges in facts:
        capture_role=None
        if scope=="auto":
            capture_role=auto_roles.get(index)
            selected=capture_role is not None
            if filmable and not selected:
                reason="混合版のため録画メイン（3Dはフィナーレ＋見せ場のみ）"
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
                          "capture_role":capture_role,
                          "reason":None if selected and filmable else reason,
                          "cutaway_ranges":ranges})
    return selection


def _capture_shots_impl(project,plan,options,root,ffmpeg,ffprobe,*,shot_ids=None,stop=None,progress=lambda s:None,backend=None,
                        angle_style=None,angle_params=None,output_suffix="",
                        angle_entries=None,tolerant=False,failures=None,
                        unified_multiangle=False,unified_replayonly=False,
                        replayonly_failures=None,session_info=None,
                        hp_bars=False):
    """Explicit selected-shot host. Never accepts commands or paths from model.
    The caller must hold the Studio process lock and supply a fresh confirmation.

    Multi-angle extra takes (Aimin 2026-12-12) reuse this host
    with scope="changed": angle_entries is a list of per-take
    dicts {shot_id, suffix, style, params, label, key} filmed in
    ONE session (one same-match scan, one HUD hide/restore), or
    angle_style/angle_params/output_suffix apply one viewpoint
    to every selected shot.  With tolerant=True a failed extra
    take is recorded into ``failures`` and skipped -- the other
    angles and the normal montage are never stopped by it.  The
    user stop still propagates.  Approval, same-match identity
    and HUD restore stay on the existing path either way.

    unified_multiangle=True (Aimin 2026-12-12: one scan, every
    camera, then make the video) films the normal takes AND
    their direction takes in this same session: one same-match
    scan, one HUD hide/restore, one trajectory sampling per
    shot shared by all its takes.  Direction takes are bound
    after the normal camera is chosen (their selection depends
    on the normal style), interleaved right after their normal
    take, and are individually tolerant -- a failed direction
    is skipped and never stops the normal montage.  Results
    keep the shot_id+suffix keys; ``session_info`` (when given)
    receives {"shots": {shot_id: {"normal_style", "angles"}},
    "angle_meta": {result_key: entry}} for the caller to split
    normal and extra takes apart.

    unified_replayonly=True (Aimin 2026-12-12: a montage made
    from the in-game replay alone) additionally films every
    shot the normal selection does NOT film, in this same
    session, as a tolerant "-replayonly" take with the
    scene-chosen camera.  Selected shots reuse their normal
    take, so together every shot has a 3D take.  A shot whose
    capture proposal is on HOLD, or whose take fails, is
    recorded in ``replayonly_failures`` and skipped -- the
    replay-only version then fills that shot with recording
    footage (recorded in its diagnostics); the normal and
    multi-angle versions are never stopped by it.  No cutaway
    range is required: the whole shot is 3D footage, nothing
    switches back to the recording inside it.
    """
    if (unified_multiangle or unified_replayonly) \
            and angle_entries is not None:
        raise PlanError("複数視点の撮影指定が重複しています")
    if not isinstance(output_suffix,str) or (
            output_suffix and not re.fullmatch(r"-[A-Za-z0-9_-]+",output_suffix)):
        raise PlanError("撮影出力の接尾辞が不正です")
    if failures is None:failures=[]
    if replayonly_failures is None:replayonly_failures=[]
    def record_failure(shot_id,entry,reason):
        record={"shot_id":shot_id,
                "key":(entry or {}).get("key"),
                "label":(entry or {}).get("label"),
                "style":(entry or {}).get("style") or angle_style,
                "suffix":(entry or {}).get("suffix",output_suffix),
                "reason":str(reason)}
        if (entry or {}).get("key")=="replayonly":
            replayonly_failures.append(record)
            progress(f"リプレイのみ版：{shot_id}の3D撮影を飛ばし、"
                     f"録画映像で補います（理由：{reason}）")
            return
        failures.append(record)
        progress(f"複数視点：{shot_id}の{(entry or {}).get('label') or '追加視点'}"
                 f"撮影を飛ばします（理由：{reason}）")
    def entry_tolerant(entry):
        return tolerant or bool((entry or {}).get("tolerant"))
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
    selection=capture_selection(plan,opts["scope"],shot_ids,handoff,
        film_all=bool(unified_multiangle and unified_replayonly))
    # fix51: game-side recording is the primary filming path
    # (lolnam方式, Aimin 2026-12-13).  Per-take failure falls
    # back to conventional capture; outcomes are recorded in
    # each take QA and in session_info for diagnostics.
    from .game_recording import (GameRecordingCircuitBreaker,
                                 game_recording_enabled)
    game_primary=game_recording_enabled()
    # fix56: 3 same-reason failures open the breaker for the
    # rest of this session (0153 wasted 16 takes).
    game_breaker=GameRecordingCircuitBreaker(threshold=3)
    # fix56: bounded self-score regeneration budget/session.
    game_regen_state={"regenerations":0,"max":3}
    if session_info is not None:
        session_info["game_recording"]={
            "enabled":game_primary,"primary":game_primary,
            "circuit_breaker":game_breaker.diagnostics,
            "unverified_on_real_machine":True,"takes":{}}
    if game_primary:
        progress("撮影：ゲーム側録画（lolnam方式）を本命にします。"
                 "失敗したテイクは従来撮影へ自動で切り替えます"
                 "（実機未検証、probe合格テイクだけ使います）")
    by_id={s["shot_id"]:s for s in shots}
    select=[by_id[row["shot_id"]] for row in selection if row["selected"]]
    if opts["scope"]=="changed" and set(shot_ids)!={s["shot_id"] for s in select}:
        raise PlanError("不明な部分撮影範囲")
    if angle_entries is not None:
        jobs=[]
        for entry in angle_entries:
            if not isinstance(entry,dict) or entry.get("shot_id") not in {x["shot_id"] for x in select} \
                    or not re.fullmatch(r"-[A-Za-z0-9_-]+",str(entry.get("suffix",""))):
                raise PlanError("複数視点の撮影指定が不正です")
            jobs.append((by_id[entry["shot_id"]],entry))
    else:
        jobs=[(shot,{"shot_id":shot["shot_id"],"suffix":output_suffix,
                     "style":angle_style,"params":angle_params,
                     "label":None,"key":None}) for shot in select]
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
        for row in selection:
            if row["selected"]:
                role_label=("フィナーレ" if row.get("capture_role")=="finale"
                            else "一番の見せ場" if row.get("capture_role")=="highlight"
                            else "全ショット3D" if row.get("capture_role")=="all_3d"
                            else "HUDなし通常版のため")
                progress(f"撮影おまかせ：{row['shot_id']}を3D撮影"
                         f"（{role_label}のため）")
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
    state=None;source=None;changed=False; results={}; saved_hud=None
    fx_session=None;cursor_park=None
    try:
        aliases=project["player_aliases"]
        roster_players=[]
        def target_player(roster):
            players=backend.players(roster)
            roster_players[:]=players
            matches=[p for p in players if all(norm(a) in p.aliases() for a in aliases)]
            if len(matches)!=1 or not aliases or len(players)!=10:
                raise PlanError("10人のリプレイから対象1名を一意に確認できません")
            return matches[0]
        player=target_player(api.playerlist())
        # Pause/1x and the manual camera following the selected
        # target are prepared by the app, not by hand.
        state=_prepare_capture_state(api,player,progress,
                                     expected_length=float(export["length"]))
        side="RED" if player.team in ("CHAOS","RED") else "BLUE"
        if not opts["approved"].get(side):raise PlanError("対象サイドの撮影カメラの事前目視承認がありません")
        # No live scan before identity/side/preconditions.
        progress("LoLリプレイの全イベントを再照合中")
        changed=True
        scan=backend.scan(api,player,stop=stop,scan_speed=8.,progress=lambda *_:None,event_mode="both")
        _cancel(stop);summary=match_scan(export,events,scan)
        progress("同一試合イベント確認OK"
                 f"（キル{summary['events']}件／時刻差 最大{summary['max_time_diff']:.3f}秒"
                 f"／アシスト差{summary['assist_diffs']}件）")
        if target_player(api.playerlist())!=player:raise PlanError("スキャン後の対象変更")
        last_shot_id=shots[-1]["shot_id"] if shots else None
        requests=[]
        for shot,entry in jobs:
            try:
                req=bind_capture_arguments(
                    shot,sync,events,scan,player,aliases,opts["approved"],
                    same_replay_confirmed=True,
                    is_finale=(shot["shot_id"]==last_shot_id),
                    angle_style=entry.get("style"),
                    angle_params=entry.get("params"))
            except Exception as exc:
                if not tolerant or (stop is not None and stop.is_set()):
                    raise
                record_failure(shot["shot_id"],entry,exc)
                continue
            requests.append((req,entry))
        if tolerant and not requests:
            progress("複数視点：追加視点を撮影できませんでした。"
                     "通常版だけで制作します")
            return {}
        if unified_multiangle or unified_replayonly:
            from .multiangle import extra_angles
            approved_union=[style for styles in
                            opts["approved"].values()
                            for style in styles]
            if session_info is not None:
                session_info.setdefault("shots",{})
                session_info.setdefault("angle_meta",{})
                session_info.setdefault("replayonly_meta",{})
                session_info.setdefault("replayonly_shots",{})
            # Replay-only takes: every shot gets one tolerant
            # closer scene-camera take (fix38), so the
            # replay-only version is all-3D and closer than
            # the normal takes.
            replayonly_requests={}
            if unified_replayonly:
                status={}
                for row in handoff.get("shots") or []:
                    if isinstance(row,dict) \
                            and row.get("shot_id") is not None:
                        status[row["shot_id"]]=row
                for shot in shots:
                    sid=shot["shot_id"]
                    # fix38: a dedicated closer take for EVERY
                    # shot, selected ones included (19:00
                    # replay-only camera was too far, target a
                    # few % of frame height).  The normal take
                    # stays the fallback if this take fails.
                    # Camera work carries the replay-only
                    # version (Aimin 2026-12-12; camera-
                    # direction / janetto research): every
                    # shot descends while pushing in, orbiting
                    # slowly in the same direction as the
                    # normal takes (positive arc, angular-
                    # speed cap in bind), on lolnam cinema
                    # when approved.
                    camera_params={
                        "motion_arc":8.0,"motion_dolly":3.0,
                        "motion_profile":"smooth",
                        "intensity":"natural",
                        # fix59: 38 -> 40 (anti-bury floor)
                        "third_elev":40.0,
                        # fix38: 0.75x distance (third_dist
                        # 1300 -> 975; descent/dolly factors
                        # unchanged, so start ~1316 / end ~878
                        # units).  Target ~15-25% of frame
                        # height around the kill.
                        "third_dist":900.0,  # fix49: back to pre-fix46 distance (750 filled ~48% frame height, hair cut off)
                        # fix59: elev_end 34 -> 40 (was below
                        # the anti-bury elevation floor)
                        "elev_start":44.0,"elev_end":40.0,
                        # fix58: was 1.25->0.82 (double descent
                        # stacked on core descent, PC 1013 zoom jump)
                        "dist_start":1.05,"dist_end":0.92}
                    entry={"shot_id":sid,"suffix":"-replayonly",
                           "tolerant":True,"key":"replayonly",
                           "label":"リプレイのみ","style":None,
                           "params":dict(camera_params)}
                    row=status.get(sid) or {}
                    if row.get("status")!="WAIT_LIVE_EVIDENCE":
                        detail=str(row.get("reason")
                                   or row.get("status") or "不明")
                        record_failure(
                            sid,entry,
                            f"撮影計画HOLD（{detail}）")
                        continue
                    try:
                        req=bind_capture_arguments(
                            shot,sync,events,scan,player,aliases,
                            opts["approved"],
                            same_replay_confirmed=True,
                            is_finale=(sid==last_shot_id),
                            angle_style=("lolnam_cinema"
                                         if "lolnam_cinema"
                                         in approved_union
                                         else None),
                            angle_params=(camera_params
                                          if "lolnam_cinema"
                                          in approved_union
                                          else None))
                    except Exception as exc:
                        if stop is not None and stop.is_set():
                            raise
                        record_failure(sid,entry,exc)
                        continue
                    entry["style"]=req.style
                    replayonly_requests[sid]=(req,entry)
                    if session_info is not None:
                        session_info["replayonly_meta"][
                            sid+"-replayonly"]=entry
                        session_info["replayonly_shots"][sid]={
                            "source":"replayonly_take",
                            "style":req.style}
            # Film in plan order: each selected shot's normal
            # take, its direction takes, then its replay-only
            # take; unselected shots film replay-only only.
            # One trajectory sampling per shot window is shared
            # by all of that shot's takes either way.
            normal_requests={req.shot_id:(req,entry)
                             for req,entry in requests}
            _angle_roles={row["shot_id"]:row.get("capture_role")
                          for row in selection}
            interleaved=[];angle_total=0
            for shot in shots:
                sid=shot["shot_id"]
                if sid not in normal_requests:
                    if sid in replayonly_requests:
                        interleaved.append(replayonly_requests[sid])
                    continue
                req,entry=normal_requests[sid]
                interleaved.append((req,entry))
                angles=(extra_angles(
                    req.style,approved_union,
                    is_finale=(sid==last_shot_id))
                    if unified_multiangle and _angle_roles.get(sid)
                    in ("finale","highlight",None) else [])
                if unified_multiangle and session_info is not None:
                    session_info["shots"][sid]={
                        "normal_style":req.style,"angles":angles}
                for index,angle in enumerate(angles,1):
                    angle_entry={"shot_id":sid,
                                 "suffix":f"-angle{index}",
                                 "angle_index":index,
                                 "tolerant":True,**angle}
                    angle_total+=1
                    try:
                        angle_req=bind_capture_arguments(
                            shot,sync,events,scan,player,aliases,
                            opts["approved"],
                            same_replay_confirmed=True,
                            is_finale=(sid==last_shot_id),
                            angle_style=angle["style"],
                            angle_params=angle["params"])
                    except Exception as exc:
                        if stop is not None and stop.is_set():
                            raise
                        record_failure(sid,angle_entry,exc)
                        continue
                    if session_info is not None:
                        session_info["angle_meta"][
                            sid+angle_entry["suffix"]]=angle_entry
                    interleaved.append((angle_req,angle_entry))
                if sid in replayonly_requests:
                    interleaved.append(replayonly_requests[sid])
            requests=interleaved
            parts=[f"通常{len(select)}テイク"]
            if unified_multiangle:
                parts.append(f"方向視点{angle_total}テイク")
            if unified_replayonly:
                parts.append("リプレイのみ用"
                             f"{len(replayonly_requests)}テイク")
            progress("1回スキャンで全カメラ撮影："
                     +"＋".join(parts)
                     +"を同じセッションで撮影します"
                     "（失敗した視点は飛ばします）")
        progress(f"撮影カメラ：キルシーンごとに選びます"
                 f"（対象：{_target_label(player)}）")
        for req,entry in requests:
            label=f"（{entry['label']}）" if entry.get("label") else ""
            progress(f"{req.shot_id}{label}のカメラ：{req.style}"
                     f"（{req.camera_reason}）")
        # HUD: hide the interface, keep champion HP bars (Trial
        # core/hud.py 方式).  Saved values are restored in finally;
        # a HUD failure never stops filming.
        saved_hud=hide_hud(api,keep_champion_bars=bool(hp_bars))
        progress(("HUD：全員の体力バーだけ残して他は隠します"
                  "（対象だけ残す設定はリプレイAPIにありません）"
                  if hp_bars else
                  "HUD：体力バーも含めて全部隠します")
                 if saved_hud else
                 "HUD：非表示にできませんでした。そのまま撮影します")
        # fix36-E: modest game-engine DOF/fog for filming only,
        # restored in finally.  Unsupported fields, a failed write
        # or a readback mismatch disable it and filming proceeds
        # exactly as before (render_fx.py).  Real-machine look is
        # unverified; say so in the log and the capture QA.
        fx_session=RenderFxSession(api,extra={
            # fix62: DOF/fog/sun are unverified and a flicker
            # suspect; keep them OFF while filming.  nearClip
            # object-erase repair (render_fx) stays.
            "depthOfFieldEnabled":False,
            "depthFogEnabled":False,
            "heightFogEnabled":False,
            "sunDirection":None}).apply()
        if fx_session.diagnostics["status"]=="applied":
            progress("撮影FX：被写界深度と霧は無効化して撮影します（fix62）"
                     "（実機未検証、撮影後に復元します）")
        else:
            progress("撮影FX：適用しませんでした。そのまま撮影します"
                     f"（{fx_session.diagnostics['reason']}）")
        # fix53b: park the cursor in the screen corner + hide it
        # for the whole filming session (2113/Gemini: cursor left
        # in frame).  Restored in finally; never stops filming.
        cursor_park=CursorPark().__enter__()
        if cursor_park.parked:
            progress("カーソル：撮影中は画面の隅へ退避して隠します"
                     "（撮影後に元の位置へ戻します）")
        source=backend.source_factory()
        source.start()
        # One trajectory sampling per shot window, shared by the
        # normal take and every direction take of that shot.
        trajectory_cache={}
        for i,(req,entry) in enumerate(requests):
            _cancel(stop)
            if target_player(api.playerlist())!=player or abs(number(api.playback().get("length"),"length")-state[1])>.05:
                raise PlanError("撮影途中のリプレイ/対象変更")
            suffix=entry.get("suffix","")
            raw=root/(req.shot_id+suffix+"-capture.mp4")
            if raw.exists() or raw.with_suffix(".wav").exists():
                if not entry_tolerant(entry):
                    raise PlanError("撮影出力上書き拒否")
                record_failure(req.shot_id,entry,"撮影出力が既にあります（上書きしません）")
                continue
            tpl=req.template
            tpl.name="CameraQA Montage "+req.shot_id+suffix  # existing measured observer
            tpl.hide_hud=True; tpl.keep_champion_bars=bool(hp_bars)
            angle_label=f"・{entry['label']}" if entry.get("label") else ""
            progress(f"3D撮影中 {i+1}/{len(requests)}{angle_label}")
            # fix40: per-take fog/DOF keyframe state; the finale
            # take gets slightly denser fog.  Failure only
            # disables FX updates, never filming.
            fx_session.apply_take(
                finale=(req.shot_id==last_shot_id))
            try:
                # One retake, only for an event-sync offset that
                # head-seek correction cannot fix (validate_take
                # raises CaptureSyncOffsetError): the filming itself
                # worked, so a fresh take of this one shot may land
                # inside the correctable range.  Never more than
                # once; a second failure falls through to the
                # truncate/stop handling below.  The failed take's
                # files are removed so the retake writes the same
                # output path (no overwrite of a kept take).
                retaken=False
                duplicate_retaken=False
                duplicate_first_ratio=None
                # fix59 E: one dark/buried retake per shot with
                # safer params; A2 floor is 700 for replay-only
                # entries, 720 otherwise.
                from .sequence_capture import (
                    KILL_DISTANCE_FLOOR,
                    REPLAYONLY_KILL_DISTANCE_FLOOR)
                kill_distance_floor=(
                    REPLAYONLY_KILL_DISTANCE_FLOOR
                    if entry.get("key")=="replayonly"
                    else KILL_DISTANCE_FLOOR)
                dark_retaken=False
                dark_first_qa=None
                dark_safer_params=None
                dark_elevation_bonus=0.0
                force_conventional=False
                sequence_fallback_reason=None
                sequence_info={}
                info=None
                game_fallback=None
                if game_primary and game_breaker.open:
                    # fix56 circuit breaker: same failure 3x in
                    # this session -- do not waste another take.
                    game_fallback={
                        "status":"circuit_open_fallback_to_conventional",
                        "reason":("ゲーム側録画が同じ理由で"
                                  f"{game_breaker.consecutive}回続けて"
                                  "失敗したため、このセッションでは"
                                  "以降試さず従来方式で撮影します"
                                  f"（直近：{game_breaker.last_reason}）"),
                        "circuit_breaker":game_breaker.diagnostics,
                        "unverified_on_real_machine":True}
                    progress(f"{req.shot_id}：{game_fallback['reason']}")
                elif game_primary:
                    try:
                        info=_record_game_side_scored(
                            api,player,tpl,req,raw,stop,progress,
                            ffmpeg,ffprobe,
                            trajectory_cache=trajectory_cache,
                            finale=(req.shot_id==last_shot_id),
                            players=roster_players,
                            recording=project.get("recording"),
                            sync=sync,breaker=game_breaker,
                            regen_state=game_regen_state,
                            kill_distance_floor=kill_distance_floor,
                            elevation_bonus_deg=dark_elevation_bonus)
                        regen=(info.get("game_recording") or {}).get(
                            "regeneration") or {}
                        if regen.get("second_failure"):
                            game_breaker.record_failure(
                                regen["second_failure"])
                        else:
                            game_breaker.record_success()
                        if isinstance(info.get("game_recording"),dict):
                            info["game_recording"][
                                "circuit_breaker"]=\
                                game_breaker.diagnostics
                        _cancel(stop)
                        dup=(info.get("duplicate_qa") or {}).get(
                            "duplicate_ratio")
                        if dup is not None and dup>0.05:
                            eff=(info.get("duplicate_qa") or {}).get(
                                "effective_fps")
                            progress(
                                f"警告：{req.shot_id}のゲーム側録画でも"
                                f"重複フレームが{dup:.0%}あります"
                                f"（実効約{eff}fps）。このまま使います")
                            info["duplicate_qa"][
                                "accepted_over_limit"]=True
                        # fix59 E dark/buried gate (game-side):
                        # one safer retake, counted against the
                        # session regeneration budget, keeping
                        # the brighter of the two takes.
                        if _is_dark_take(info) and not dark_retaken:
                            if stop is not None and stop.is_set():
                                info["dark_qa"][
                                    "accepted_over_limit"]=True
                                info["dark_qa"][
                                    "retake_skipped_reason"]="cancelled"
                            elif int(game_regen_state.get(
                                    "regenerations",0))>=int(
                                    game_regen_state.get("max",3)):
                                info["dark_qa"][
                                    "accepted_over_limit"]=True
                                info["dark_qa"][
                                    "retake_skipped_reason"]=(
                                    "session_regeneration_cap")
                                progress(
                                    f"{req.shot_id}：暗いフレームが"
                                    "連続していますが、撮り直し予算"
                                    "上限のためこのまま使います")
                            else:
                                dark_retaken=True
                                dark_first_qa=dict(info["dark_qa"])
                                game_regen_state["regenerations"]=int(
                                    game_regen_state.get(
                                        "regenerations",0))+1
                                dark_safer_params=(
                                    _apply_dark_retake_params(tpl))
                                dark_elevation_bonus=(
                                    DARK_RETAKE_ELEVATION_BONUS_DEG)
                                progress(
                                    f"{req.shot_id}：暗いフレームが"
                                    "連続しています（カメラが地形に"
                                    "埋まった疑い）。仰角+8度・距離"
                                    "x1.15の安全側で1回撮り直します")
                                backup=raw.with_name(
                                    raw.stem+"-dark-attempt1.mp4")
                                backup_wav=backup.with_suffix(".wav")
                                for src,dst in (
                                        (raw,backup),
                                        (raw.with_suffix(".wav"),
                                         backup_wav)):
                                    try:dst.unlink()
                                    except OSError:pass
                                    try:src.replace(dst)
                                    except OSError:pass
                                try:
                                    info2=_record_game_side_scored(
                                        api,player,tpl,req,raw,stop,
                                        progress,ffmpeg,ffprobe,
                                        trajectory_cache=(
                                            trajectory_cache),
                                        finale=(
                                            req.shot_id
                                            ==last_shot_id),
                                        players=roster_players,
                                        recording=project.get(
                                            "recording"),
                                        sync=sync,
                                        breaker=game_breaker,
                                        regen_state=game_regen_state,
                                        kill_distance_floor=(
                                            kill_distance_floor),
                                        elevation_bonus_deg=(
                                            dark_elevation_bonus))
                                except Exception as exc2:
                                    for src,dst in (
                                            (backup,raw),
                                            (backup_wav,
                                             raw.with_suffix(
                                                 ".wav"))):
                                        try:dst.unlink()
                                        except OSError:pass
                                        try:src.replace(dst)
                                        except OSError:pass
                                    _annotate_dark_retake(
                                        info,dark_first_qa,1,
                                        dark_safer_params,
                                        second_failure=exc2)
                                    if str(exc2)=="CANCELLED_NO_RETRY" or (
                                            stop is not None
                                            and stop.is_set()):
                                        raise
                                    progress(
                                        f"{req.shot_id}：暗フレーム"
                                        "撮り直しが使えなかったため"
                                        "最初のテイクを使います"
                                        f"（理由：{exc2}）")
                                else:
                                    qa2=info2.get("dark_qa") or {}
                                    brighter=(
                                        not qa2.get("buried_dark")
                                        or (qa2.get(
                                                "max_consecutive_dark",
                                                99)
                                            <dark_first_qa.get(
                                                "max_consecutive_dark",
                                                99))
                                        or (qa2.get(
                                                "max_consecutive_dark",
                                                99)
                                            ==dark_first_qa.get(
                                                "max_consecutive_dark",
                                                99)
                                            and (qa2.get(
                                                    "min_mean_luma")
                                                 or 0)
                                            >(dark_first_qa.get(
                                                "min_mean_luma")
                                              or 0)))
                                    if brighter:
                                        for path in (backup,
                                                     backup_wav):
                                            try:path.unlink()
                                            except OSError:pass
                                        info=_annotate_dark_retake(
                                            info2,dark_first_qa,2,
                                            dark_safer_params)
                                    else:
                                        for src,dst in (
                                                (backup,raw),
                                                (backup_wav,
                                                 raw.with_suffix(
                                                     ".wav"))):
                                            try:dst.unlink()
                                            except OSError:pass
                                            try:src.replace(dst)
                                            except OSError:pass
                                        info=_annotate_dark_retake(
                                            info,dark_first_qa,1,
                                            dark_safer_params)
                    except Exception as exc:
                        if str(exc)=="CANCELLED_NO_RETRY" or (
                                stop is not None and stop.is_set()):
                            raise
                        info=None
                        opened=game_breaker.record_failure(exc)
                        # fix56: probe/completion/failed-webm
                        # evidence rides into the fallback record.
                        game_fallback={
                            "status":"fallback_to_conventional",
                            "reason":str(exc),
                            "circuit_breaker":
                                game_breaker.diagnostics,
                            "unverified_on_real_machine":True}
                        exc_diag=getattr(
                            exc,"game_recording_diagnostics",None)
                        if isinstance(exc_diag,dict):
                            for key,value in exc_diag.items():
                                game_fallback.setdefault(key,value)
                            game_fallback["status"]=\
                                "fallback_to_conventional"
                            game_fallback["reason"]=str(exc)
                        progress(
                            f"{req.shot_id}：ゲーム側録画が使えなかった"
                            f"ため従来方式で撮影します（理由：{exc}）")
                        if opened:
                            progress(
                                "ゲーム側録画：同じ理由の失敗が"
                                f"{game_breaker.consecutive}回続いた"
                                "ため、このセッションでは以降"
                                "ゲーム側録画を試さず従来方式で"
                                "撮影します")
                        # *-game-failed.webm is evidence: keep it.
                        for failed in (
                                raw,raw.with_suffix(".wav"),
                                raw.with_name(raw.stem+"-game.webm")):
                            try:failed.unlink()
                            except OSError:pass
                        _restore_manual_camera(api,player,progress)
                while info is None:
                    try:
                        if force_conventional:
                            take=backend.record(
                                api,source,player,tpl,req.start,req.end,
                                list(req.kills),raw,stop,progress,
                                backend.audio_factory)
                            sequence_info={
                                "mode":"conventional_fallback",
                                "unverified":True,
                                "reason":sequence_fallback_reason}
                        else:
                            take,sequence_info=_record_with_sequence(
                                api,backend,source,player,tpl,req,raw,
                                stop,progress,
                                trajectory_cache=trajectory_cache,
                                finale=(req.shot_id==last_shot_id),
                                players=roster_players,
                                kill_distance_floor=kill_distance_floor,
                                elevation_bonus_deg=dark_elevation_bonus)
                        _cancel(stop)
                        info=validate_take(take,raw,req,ffmpeg,ffprobe,progress)
                        info["sequence_camera"]=sequence_info
                        # fix59 E dark/buried gate (conventional):
                        # one safer retake in this same loop,
                        # checked before the duplicate retake so
                        # the safer params get their chance first.
                        if _is_dark_take(info) and not dark_retaken:
                            if stop is not None and stop.is_set():
                                info["dark_qa"][
                                    "accepted_over_limit"]=True
                                info["dark_qa"][
                                    "retake_skipped_reason"]="cancelled"
                            else:
                                dark_retaken=True
                                dark_first_qa=dict(info["dark_qa"])
                                dark_safer_params=(
                                    _apply_dark_retake_params(tpl))
                                dark_elevation_bonus=(
                                    DARK_RETAKE_ELEVATION_BONUS_DEG)
                                progress(
                                    f"{req.shot_id}：暗いフレームが"
                                    "連続しています（カメラが地形に"
                                    "埋まった疑い）。仰角+8度・距離"
                                    "x1.15の安全側で1回撮り直します")
                                for failed in (raw,
                                               raw.with_suffix(".wav")):
                                    try:failed.unlink()
                                    except FileNotFoundError:pass
                                info=None  # dark retake loop guard
                                continue
                        if dark_retaken and dark_first_qa is not None \
                                and isinstance(info.get("dark_qa"),dict) \
                                and "retake" not in info["dark_qa"]:
                            _annotate_dark_retake(
                                info,dark_first_qa,2,
                                dark_safer_params)
                        dup=(info.get("duplicate_qa") or {}).get(
                            "duplicate_ratio")
                        if dup is not None and dup>0.05:
                            if not duplicate_retaken and not (
                                    stop is not None
                                    and stop.is_set()):
                                duplicate_retaken=True
                                duplicate_first_ratio=dup
                                progress(
                                    f"{req.shot_id}の重複フレームが"
                                    f"{dup:.0%}（目安5%未満）のため、"
                                    "このショットだけ1回撮り直します")
                                for failed in (raw,
                                               raw.with_suffix(".wav")):
                                    try:failed.unlink()
                                    except FileNotFoundError:pass
                                info=None  # fix51: retake loop guard
                                continue
                            eff=(info.get("duplicate_qa") or {}).get(
                                "effective_fps")
                            progress(
                                f"警告：{req.shot_id}の重複フレームは"
                                f"{dup:.0%}のままです（実効約{eff}fps、"
                                "撮り直し後も改善せず）。"
                                + ("実効30fps未満のため滑らかさは"
                                   "大きく落ちます。撮影負荷"
                                   "（解像度／他アプリ）を確認して"
                                   "ください。" if eff is not None
                                   and eff < 30 else
                                   "このまま使います。"))
                            info["duplicate_qa"]["accepted_over_limit"]=True
                            if eff is not None and eff < 30:
                                info["duplicate_qa"][
                                    "below_30fps"]=True
                        if duplicate_retaken and isinstance(
                                info.get("duplicate_qa"),dict):
                            info["duplicate_qa"]["retaken"]=True
                            info["duplicate_qa"][
                                "first_duplicate_ratio"]=(
                                duplicate_first_ratio)
                        break
                    except CaptureSyncOffsetError as exc:
                        if retaken or (stop is not None and stop.is_set()):
                            raise
                        retaken=True
                        progress(
                            f"{req.shot_id}の撮影イベント同期差が補正"
                            f"できない範囲でした（{exc}）。"
                            "このショットだけ1回撮り直します")
                        for failed in (raw,raw.with_suffix(".wav")):
                            try:failed.unlink()
                            except FileNotFoundError:pass
                    except PlanError as exc:
                        # A sequence take that fails validation (e.g.
                        # the camera rig fell back to manual top,
                        # PC 2026-12-12) must not stop production:
                        # retake this shot once the conventional
                        # way.  A conventional take failing the same
                        # way still falls through to truncate/stop.
                        if force_conventional \
                                or sequence_info.get("mode")!="sequence" \
                                or (stop is not None and stop.is_set()):
                            raise
                        force_conventional=True
                        sequence_fallback_reason=str(exc)
                        progress(
                            f"{req.shot_id}：キーフレーム撮影の結果が"
                            f"使えなかったため従来方式で撮り直します"
                            f"（理由：{exc}）")
                        for failed in (raw,raw.with_suffix(".wav")):
                            try:failed.unlink()
                            except FileNotFoundError:pass
                        _restore_manual_camera(api,player,progress)
            except Exception as exc:
                # Aimin's rule: a clip that runs out or a shot that
                # cannot be filmed ends the montage there and the
                # completed shots are exported, instead of stopping
                # the whole production.  Truncation is limited to
                # filming material shortage/failure: the user stop,
                # identity changes (checked above, outside this try)
                # and partial-recapture revisions (scope=changed,
                # whose plan must stay aligned with the parent)
                # still stop loudly, as does a failure on the very
                # first plan shot (nothing to export).
                if str(exc)=="CANCELLED_NO_RETRY" or (
                        stop is not None and stop.is_set()):
                    raise
                if entry_tolerant(entry):
                    # A failed extra angle is skipped; partial
                    # files are removed so the composite step
                    # can never pick up a broken take.
                    for failed in (raw,raw.with_suffix(".wav")):
                        try:failed.unlink()
                        except OSError:pass
                    record_failure(req.shot_id,entry,exc)
                    continue
                plan_index=next(
                    (j for j,s in enumerate(shots)
                     if s["shot_id"]==req.shot_id),0)
                if opts["scope"]=="changed" or plan_index==0:
                    raise
                if isinstance(exc,ReplayApiError) and is_connection_error(exc):
                    reason=connection_lost_message(exc)
                else:
                    reason=str(exc) or exc.__class__.__name__
                dropped=truncate_plan(plan,plan_index,{
                    "kind":"capture_failure",
                    "failed_shot_id":req.shot_id,
                    "failed_shot_number":plan_index+1,
                    "reason":reason})
                progress(
                    f"{plan_index+1}ショット目（{req.shot_id}）の撮影が"
                    f"使えなかったため、{plan_index}ショット目までで"
                    "終わりにして書き出します"
                    f"（理由：{reason}）。"
                    f"残り{len(dropped)}ショットは切り捨てました")
                if plan["truncation"]["events"][-1].get(
                        "all_kill_scenes_dropped"):
                    progress(ALL_KILL_SCENES_DROPPED_WARNING)
                break
            if game_fallback is not None and \
                    "game_recording" not in info:
                info["game_recording"]=game_fallback
            if session_info is not None:
                session_info.setdefault("game_recording",{
                    "enabled":game_primary,"takes":{}})
                session_info["game_recording"].setdefault(
                    "takes",{})[req.shot_id+suffix]=\
                    info.get("game_recording")
                session_info["game_recording"][
                    "circuit_breaker"]=game_breaker.diagnostics
                session_info["game_recording"][
                    "regeneration_state"]=dict(game_regen_state)
            info["camera_style"]=req.style
            info["camera_reason"]=req.camera_reason
            if entry.get("label"):
                info["angle_label"]=entry["label"]
                info["angle_key"]=entry.get("key")
                info["angle_params"]=dict(entry.get("params") or {})
            if fx_session is not None:
                # Shared dict: restore() in finally updates the
                # outcome in place, so the manifest QA shows it.
                info["render_fx"]=fx_session.diagnostics
            results[req.shot_id+suffix]={"video":raw.name,"audio":raw.with_suffix(".wav").name,"qa":info}
    finally:
        try:
            if cursor_park is not None:
                cursor_park.__exit__(None,None,None)
        finally:
            try:
                if source is not None:source.stop()
            finally:
                try:
                    if fx_session is not None:fx_session.restore()
                finally:
                    try:
                        restore_hud(api,saved_hud)  # unconditional: retries pending
                    finally:
                        try:
                            if changed:_leave_paused(api)
                        finally:api.close()
    return results


def _collect_event_export_impl(project,options,dest,*,stop=None,progress=lambda s:None,backend=None):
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
        aliases=project["player_aliases"]
        def select():
            players=backend.players(api.playerlist())
            valid=[p for p in players if aliases and all(norm(a) in p.aliases() for a in aliases)]
            if len(players)!=10 or len(valid)!=1:raise PlanError("対象プレイヤー一意性HOLD")
            return valid[0]
        player=select()
        state=_prepare_capture_state(api,player,progress)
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
            if changed:_leave_paused(api)
        finally:api.close()
    import json
    with Path(dest).open("x",encoding="utf-8") as f:
        json.dump(result,f,ensure_ascii=False,allow_nan=False)
    return result


def _convert_replay_error(fn):
    """Replay API failures become PlanError with Japanese guidance.

    A broken connection (LoL client crashed mid-scan / mid-filming)
    must not surface as the raw English socket exception; the
    original message is kept in parentheses for the log.
    """
    try:
        return fn()
    except ReplayApiError as e:
        if is_connection_error(e):
            raise PlanError(connection_lost_message(e)) from e
        raise PlanError(str(e)) from e


def capture_shots(project,plan,options,root,ffmpeg,ffprobe,*,shot_ids=None,stop=None,progress=lambda s:None,backend=None,hp_bars=False):
    return _convert_replay_error(lambda: _capture_shots_impl(
        project,plan,options,root,ffmpeg,ffprobe,shot_ids=shot_ids,
        stop=stop,progress=progress,backend=backend,hp_bars=hp_bars))


def capture_multiangle_shots(project,plan,options,root,ffmpeg,ffprobe,*,
                             normal_captures,stop=None,
                             progress=lambda s:None,backend=None):
    """Film the extra viewpoints of every normally-filmed shot.

    One tolerant changed-scope session: the same approval,
    same-match scan and HUD handling as the normal filming.
    Returns {"takes": {shot_id: [take, ...]}, "failures": [...],
    "shots": {shot_id: {"normal_style":..., "angles":[...]}}}
    where each take carries angle_index (1-based, in filming
    order), key/label/style/params and the capture record.
    A session-level failure (no replay window, identity change)
    is recorded and returned, never raised -- the normal
    montage must succeed without the extra angles.  Only the
    user stop propagates."""
    from .multiangle import extra_angles
    opts=validate_capture_options(options)
    result={"takes":{},"failures":[],"shots":{}}
    if opts is None or opts["scope"]=="scan" or not normal_captures:
        return result
    approved_union=[style for styles in opts["approved"].values()
                    for style in styles]
    entries=[];meta={}
    plan_shots=plan.get("shots") or []
    last_shot_id=plan_shots[-1].get("shot_id") if plan_shots else None
    for shot in plan_shots:
        sid=shot.get("shot_id")
        record=(normal_captures or {}).get(sid)
        if not record:
            continue
        normal_style=(record.get("qa") or {}).get("camera_style")
        angles=extra_angles(normal_style,approved_union,
                            is_finale=(sid==last_shot_id))
        result["shots"][sid]={"normal_style":normal_style,
                              "angles":angles}
        for index,angle in enumerate(angles,1):
            entry={"shot_id":sid,"suffix":f"-angle{index}",
                   "angle_index":index,**angle}
            entries.append(entry)
            meta[sid+entry["suffix"]]=entry
    if not entries:
        progress("複数視点：追加できる視点がありません。"
                 "通常版だけで制作します")
        return result
    progress(f"複数視点：追加視点を{len(entries)}テイク撮影します"
             "（失敗した視点は飛ばして通常版を止めません）")
    failures=[]
    changed_opts=dict(opts,scope="changed")
    try:
        raw=_convert_replay_error(lambda: _capture_shots_impl(
            project,plan,changed_opts,root,ffmpeg,ffprobe,
            shot_ids=sorted({e["shot_id"] for e in entries}),
            stop=stop,progress=progress,backend=backend,
            angle_entries=entries,tolerant=True,failures=failures))
    except Exception as exc:
        if str(exc)=="CANCELLED_NO_RETRY" or (
                stop is not None and stop.is_set()):
            raise
        result["failures"].append(
            {"shot_id":None,"key":None,"label":None,"style":None,
             "suffix":"","reason":str(exc) or exc.__class__.__name__})
        progress(f"複数視点：追加視点の撮影ができませんでした（{exc}）。"
                 "通常版だけで制作します")
        result["failures"].extend(failures)
        return result
    result["failures"].extend(failures)
    for key,record in raw.items():
        entry=meta.get(key)
        if entry is None:
            continue
        take={"angle_index":entry["angle_index"],
              "key":entry["key"],"label":entry["label"],
              "style":entry["style"],"params":dict(entry["params"]),
              "video":record["video"],"audio":record["audio"],
              "qa":record["qa"]}
        result["takes"].setdefault(entry["shot_id"],[]).append(take)
    for takes in result["takes"].values():
        takes.sort(key=lambda t:t["angle_index"])
    filmed=sum(len(v) for v in result["takes"].values())
    progress(f"複数視点：追加視点{filmed}/{len(entries)}テイク撮影できました")
    return result


def capture_shots_with_multiangle(project,plan,options,root,ffmpeg,ffprobe,*,
                                  stop=None,progress=lambda s:None,
                                  backend=None,multiangle=False,
                                  replayonly=False,hp_bars=False):
    """Normal + direction takes in ONE filming session.

    Aimin 2026-12-12: do not scan twice -- one same-match scan,
    film every camera (normal take plus its direction takes per
    shot, trajectory sampled once per shot), then make the
    video.  Returns {"normal": {shot_id: record},
    "multiangle": {"takes": ..., "failures": ..., "shots": ...}}
    where the multiangle part has exactly capture_multiangle_
    shots' shape, so production compositing is unchanged.  A
    failed direction take is recorded and skipped; normal-take
    failures keep capture_shots' behaviour (truncate/stop).
    capture_shots / capture_multiangle_shots remain available
    for standalone use.

    multiangle=False films no direction takes (the session is
    then only for replayonly).  replayonly=True also films
    every shot the normal selection does not film, in the
    same session, and returns it under "replayonly":
    {"takes": {shot_id: record}, "failures": [...],
    "shots": {shot_id: {"source": ...}}} -- selected shots
    reuse their normal take, so normal + replayonly takes
    cover every shot in 3D.  A failed replay-only take is
    recorded and skipped, never fatal."""
    opts=validate_capture_options(options)
    empty={"takes":{},"failures":[],"shots":{}}
    if opts is None or opts["scope"]=="scan":
        return {"normal":{},"multiangle":dict(empty),
                "replayonly":dict(empty)}
    failures=[];replayonly_failures=[];session_info={}
    raw=_convert_replay_error(lambda: _capture_shots_impl(
        project,plan,opts,root,ffmpeg,ffprobe,stop=stop,
        progress=progress,backend=backend,tolerant=False,
        failures=failures,unified_multiangle=bool(multiangle),
        unified_replayonly=bool(replayonly),
        replayonly_failures=replayonly_failures,
        session_info=session_info,hp_bars=hp_bars))
    normal={};takes={};replayonly_takes={}
    meta=session_info.get("angle_meta") or {}
    replayonly_meta=session_info.get("replayonly_meta") or {}
    for key,record in raw.items():
        if key in replayonly_meta:
            replayonly_takes[replayonly_meta[key]["shot_id"]]=record
            continue
        entry=meta.get(key)
        if entry is None:
            normal[key]=record
            continue
        take={"angle_index":entry["angle_index"],
              "key":entry["key"],"label":entry["label"],
              "style":entry["style"],"params":dict(entry["params"]),
              "video":record["video"],"audio":record["audio"],
              "qa":record["qa"]}
        takes.setdefault(entry["shot_id"],[]).append(take)
    for shot_takes in takes.values():
        shot_takes.sort(key=lambda t:t["angle_index"])
    if multiangle:
        filmed=sum(len(v) for v in takes.values())
        progress(f"複数視点：方向視点{filmed}テイク撮影できました"
                 "（通常テイクと同じ1回のスキャンで撮影）")
    if replayonly:
        progress("リプレイのみ版：通常ショット"
                 f"{len(replayonly_takes)}テイク撮影できました"
                 "（通常テイクと同じ1回のスキャンで撮影）")
    return {"normal":normal,
            "multiangle":{"takes":takes,"failures":failures,
                          "shots":session_info.get("shots") or {}},
            "replayonly":{"takes":replayonly_takes,
                          "failures":replayonly_failures,
                          "shots":session_info.get(
                              "replayonly_shots") or {}}}


def collect_event_export(project,options,dest,*,stop=None,progress=lambda s:None,backend=None):
    return _convert_replay_error(lambda: _collect_event_export_impl(
        project,options,dest,stop=stop,progress=progress,backend=backend))
