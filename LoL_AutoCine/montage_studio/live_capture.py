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

# fix63: dark / duplicate / flicker / single-frame-glitch
# defects are deterministic for the same shot and camera
# (1842: identical glitch timestamps in both takes), so they
# NEVER retake the same shot/mode.  The only remaining retake
# is an event-sync offset head-seek correction cannot fix
# (recorder overhead, not a deterministic picture defect),
# once per shot.
#
# fix64 QA tiers (a QA-failed take never ships silently):
# * game-side take: duration_ratio outside [0.70, 1.15] (or
#   effective fps <30) discarded at probe; inside the band a
#   setpts retime restores the expected duration (fix69).
#   camera-solve qa_failed, buried-dark, duplicate
#   (fix70: judged by effective fps -- a 46-50fps take with
#   18-23% duplicates beats the 31-33% conventional fallback
#   and is accepted; below 40 effective fps it rejects),
#   freeze run >=20, flicker (median/jump excess), and
#   glitches unrepairable/remaining all raise PlanError and
#   the shot falls back to conventional filming.  Glitch
#   repair is insurance only, by neighbour replacement
#   (previous-frame duplicate), never prev/next blend ghost.
# * sequence conventional take: qa_failed raises before
#   filming, so _record_with_sequence falls back to plain
#   per-frame conventional filming; flicker/glitch-remaining
#   in validation likewise forces that one conventional
#   retake (existing PlanError handling in capture loop).
# * fix66: a sequence take over 20% duplicate frames is
#   rejected and re-filmed conventionally; conventional
#   pose sends are throttled to 15-30Hz + micro-change skip
#   (ThrottledCameraProxy, MONTAGE_CAMERA_SEND_HZ).
# * FINAL fallback (per-frame conventional): duplicate/dark
#   only are accepted with warnings + accepted_over_limit
#   recorded (_accept_defect_warnings), so a deterministic
#   capture-load/terrain defect cannot make production
#   impossible.  Flicker, glitch-remaining, and unmeasured QA
#   still raise PlanError there too; the capture loop then
#   truncates to completed shots / skips a tolerant angle /
#   stops on the first shot -- it never ships the flickering
#   take as if it had passed.
#
# fix73 (DeepSeek+Qwen, PC 2026-12-15 13:16): a soft-only
# camera QA failure (velocity_change x1) no longer discards
# the shot -- with conventional fallback banned (fix72) it
# truncated shots 2-5 into a 2.6s video.  Soft violations
# keep the shot as degraded (gentler re-solve first, weaker
# presentation after capture); hard framing violations
# still raise.  Duplicate/flicker take QA is judged on
# unique frames (dedup_qa, judgment only -- the video is
# never time-packed); unique effective fps >=30 accepts as
# degraded.  External/conventional fallback stays banned.


def _qa_and_repair_take(raw,ffmpeg,start_frame,frame_count,
                        kill_frames,progress,label,
                        reject_dark=False,strict=False,
                        duplicate_reject_ratio=None):
    """Combined take QA + single-frame glitch repair.

    One cheap whole-window decode measures duplicate / dark /
    glitch counts and kill-localised flicker.  Detected
    glitches are repaired in place by neighbour replacement
    (previous-frame duplicate, fix64 -- never blend ghost)
    and the take is re-measured; acceptance is by remaining
    COUNT (must be 0).  Raises PlanError when QA cannot be
    measured, flicker (median or jump excess) remains after
    repair, or glitches are unrepairable / remain -- in
    every mode.  ``strict=True`` (game-side takes) additionally
    rejects buried-dark, duplicate ratio over
    TAKE_DUPLICATE_RATIO_MAX, and a freeze run of
    TAKE_FREEZE_RUN_MAX identical frames, so the caller
    switches to conventional filming instead of accepting
    the defect; ``reject_dark`` is kept for compatibility and
    implies the dark part of strict.  Duplicate/freeze are
    judged on the PRE-repair measurement, because neighbour
    replacement itself creates one duplicate per repaired
    glitch and must not fail its own insurance.  The final
    conventional fallback (strict=False) leaves duplicate/
    dark to _accept_defect_warnings.  Returns the QA dict
    plus phase timings and the strict-gate record."""
    from .camera_diagnostics import (
        GLITCH_REPAIR_DEFAULT_MODE, TAKE_DUPLICATE_RATIO_MAX,
        TAKE_FREEZE_RUN_MAX, measure_take_qa,
        repair_single_frame_glitches)
    repair_mode=GLITCH_REPAIR_DEFAULT_MODE
    timings={}
    degraded_reasons=[]
    qa=measure_take_qa(raw,ffmpeg,start_frame=start_frame,
                       frame_count=frame_count,
                       kill_frames=kill_frames)
    if qa is None:
        raise PlanError(
            f"{label}テイク検査（重複/暗フレーム/チラつき/"
            "ゴミフレーム）が測れなかったためこのテイクは"
            "採用しません")
    timings["qa_measure_seconds"]=qa.pop("qa_measure_seconds",None)
    # Pre-repair duplicate/freeze: the strict gate basis
    # (neighbour-replacement repair adds duplicates itself).
    pre_duplicate=dict(qa.get("duplicate_qa") or {})
    if (reject_dark or strict) and \
            (qa.get("dark_qa") or {}).get("buried_dark"):
        raise PlanError(
            f"{label}暗フレーム検出（カメラが地形に埋まった疑い、"
            f"最大{qa['dark_qa'].get('max_consecutive_dark')}"
            "サンプル連続）。QA不合格のためこのテイクは"
            "採用せず、撮り直さず従来方式へ切り替えます")
    # fix66 duplicate gate: a non-final tier (sequence take)
    # over the reject ratio (20%) is not accepted -- raising
    # here re-films conventionally.  Only the final fallback
    # (duplicate_reject_ratio=None) may accept, with warning.
    if duplicate_reject_ratio is not None and not strict:
        dup=pre_duplicate.get("duplicate_ratio")
        if dup is not None and dup>duplicate_reject_ratio:
            raise PlanError(
                f"{label}重複フレーム過多（{dup:.0%}、許容"
                f"{duplicate_reject_ratio:.0%}、実効約"
                f"{pre_duplicate.get('effective_fps')}fps）。"
                "QA不合格のためこのテイクは採用せず、"
                "従来方式で撮り直します")
    if strict:
        # fix70: duplicate judged by effective fps, not the
        # old 5% ratio -- 10:04 PC game-side/external takes
        # at 46-50 effective fps (18-23% duplicates) were
        # discarded for 31-33% conventional filming, which
        # is strictly jerkier.  Accept >=40 effective fps;
        # below that (or unmeasured over the 5% target)
        # still rejects.  Freeze/dark/flicker unchanged.
        dup=pre_duplicate.get("duplicate_ratio")
        eff=pre_duplicate.get("effective_fps")
        # fix73: judged after duplicate removal (unique
        # frames); >=30 unique effective fps is degraded-
        # accepted instead of discarding the shot (which,
        # with fallback banned, truncated the montage).
        dedup=qa.get("dedup_qa") or {}
        unique_eff=dedup.get("effective_fps")
        if dup is not None and dup>TAKE_DUPLICATE_RATIO_MAX:
            if unique_eff is not None and unique_eff>=30:
                degraded_reasons.append(
                    f"重複{dup:.0%}を除去後判定で採用"
                    f"（ユニーク実効{unique_eff}fps、"
                    "演出を弱めます）")
            elif not (eff is not None and eff>=40):
                raise PlanError(
                    f"{label}重複フレーム過多（{dup:.0%}、"
                    f"実効約{eff}fps、許容は除去後実効"
                    "30fps以上）。"
                    "QA不合格のためこのテイクは採用せず、"
                    "従来方式へ切り替えます")
        freeze=pre_duplicate.get("duplicate_longest_run")
        if freeze is not None and freeze>=TAKE_FREEZE_RUN_MAX:
            raise PlanError(
                f"{label}静止フレーム連続（最長{freeze}フレーム、"
                f"許容{TAKE_FREEZE_RUN_MAX}未満）。QA不合格の"
                "ためこのテイクは採用せず、従来方式へ"
                "切り替えます")
    glitch=qa["glitch_qa"]
    if glitch.get("detected_count"):
        if not glitch.get("repairable"):
            raise PlanError(
                f"{label}単発ゴミフレームが"
                f"{glitch['detected_count']}枚と多すぎて修復では"
                "隠せません（カメラ競合の疑い）")
        absolute=[i+glitch["window_start_frame"]
                  for i in glitch["glitch_frame_indices"]]
        try:
            repair=repair_single_frame_glitches(
                raw,ffmpeg,absolute,mode=repair_mode,verify=False)
        except Exception as exc:
            raise PlanError(
                f"{label}ゴミフレーム修復に失敗しました（{exc}）")
        timings["glitch_repair_seconds"]=repair.get(
            "repair_seconds")
        progress(
            f"{label}単発ゴミフレーム{glitch['detected_count']}枚を"
            "前フレーム複写（近傍置換）で修復しました"
            "（ブレンドのゴースト回避、撮り直しでは直らない"
            "決定的な現象のため）")
        qa2=measure_take_qa(raw,ffmpeg,start_frame=start_frame,
                            frame_count=frame_count,
                            kill_frames=kill_frames)
        if qa2 is None:
            raise PlanError(
                f"{label}ゴミフレーム修復後の再検査が測れなかった"
                "ためこのテイクは採用しません")
        timings["qa_remeasure_seconds"]=qa2.pop(
            "qa_measure_seconds",None)
        remaining=qa2["glitch_qa"]["detected_count"]
        qa=qa2
        qa["glitch_qa"]={**glitch,
                         "repaired_count":repair["repaired_count"],
                         "remaining_count":remaining,
                         "mode":repair_mode,
                         "repair_seconds":repair.get(
                             "repair_seconds")}
        if remaining:
            raise PlanError(
                f"{label}ゴミフレーム修復後も{remaining}枚"
                "残っています。QA不合格のためこのテイクは"
                "採用しません")
    else:
        qa["glitch_qa"]={**glitch,"repaired_count":0,
                         "remaining_count":0,"mode":repair_mode}
    flicker=qa.get("flicker_qa") or {}
    if flicker.get("flicker"):
        # fix73: duplicate runs distort the raw flicker
        # stats; if unique-frame flicker passes, keep the
        # shot degraded instead of discarding it.
        unique_flicker=((qa.get("dedup_qa") or {})
                        .get("flicker_unique") or {})
        if unique_flicker and not unique_flicker.get("flicker"):
            degraded_reasons.append(
                "チラつき判定は重複除去後（ユニーク"
                "フレーム）で合格のため弱い演出で採用")
            flicker=dict(flicker)
            flicker["dedup_accepted"]=True
            qa["flicker_qa"]=flicker
        else:
            raise PlanError(
                f"{label}チラつき検出（カメラ跳ね）"
                f"diff1中央値{flicker.get('diff1_median')}"
                f"（許容{flicker.get('diff1_median_max')}以下）／"
                f"跳ねフレーム{flicker.get('jump_frame_count')}枚"
                f"（率{flicker.get('jump_frame_ratio')}、許容"
                f"{flicker.get('jump_ratio_max')}以下）。"
                "QA不合格のためこのテイクは採用しません")
    qa["strict_gate"]={
        "strict":bool(strict),
        "duplicate_reject_ratio":duplicate_reject_ratio,
        "reject_dark":bool(reject_dark or strict),
        "duplicate_basis":"pre_repair",
        "pre_repair_duplicate_qa":pre_duplicate,
        "repair_mode":repair_mode}
    qa["phase_timings"]=timings
    if degraded_reasons:
        qa["degraded"]=True
        qa["degraded_reasons"]=degraded_reasons
        for reason in degraded_reasons:
            progress(f"{label}QA degraded採用：{reason}")
    return qa


def _accept_defect_warnings(info,shot_id,progress,
                            final_fallback=True):
    """Final-fallback acceptance of duplicate/dark only.

    fix64: this must NOT be used to pass a game-side take --
    game-side duplicate/dark/freeze already raised PlanError
    in _qa_and_repair_take(strict=True) and fell back to
    conventional filming.  It exists solely for the final
    conventional fallback, where rejecting duplicate/dark
    too would make production impossible for a deterministic
    capture-load/terrain defect; the verdict is recorded as
    accepted_over_limit + final_fallback_accepted and warned
    in the log, never silent.  Flicker / glitch-remaining /
    unmeasured QA are not accepted here at all (they raise
    in _qa_and_repair_take before this is reached)."""
    if not final_fallback:
        # Defensive: a non-final caller asking to accept is a
        # wiring bug; refuse instead of shipping the defect.
        dup_qa=info.get("duplicate_qa") or {}
        dup=dup_qa.get("duplicate_ratio")
        freeze=dup_qa.get("duplicate_longest_run")
        eff=dup_qa.get("effective_fps")
        # fix73: dedup-judged degraded takes (unique eff
        # >=30) were already accepted in _qa_and_repair_take;
        # this guard must not re-reject them into truncation.
        unique_eff=(info.get("dedup_qa") or {}).get(
            "effective_fps")
        if (dup is not None and dup>0.05
                and not (eff is not None and eff>=40)
                and not (unique_eff is not None
                         and unique_eff>=30)) or \
                (freeze is not None and freeze>=20) or \
                (info.get("dark_qa") or {}).get("buried_dark"):
            raise PlanError(
                f"{shot_id}：QA不合格（重複/暗フレーム）の"
                "テイクは最終フォールバック以外では"
                "受け入れません")
        return
    dup_qa=info.get("duplicate_qa") or {}
    dup=dup_qa.get("duplicate_ratio")
    if dup is not None:
        # fix66: record the explicit gate verdict; over the
        # 20% reject limit this is a warned final-fallback
        # acceptance, never a QA pass.
        from .camera_diagnostics import duplicate_gate_verdict
        dup_qa["duplicate_gate"]=duplicate_gate_verdict(
            dup,final_fallback=True)
    if dup is not None and dup>0.05:
        eff=dup_qa.get("effective_fps")
        dup_qa["accepted_over_limit"]=True
        dup_qa["final_fallback_accepted"]=True
        if eff is not None and eff<30:
            dup_qa["below_30fps"]=True
        progress(
            f"警告：{shot_id}の重複フレームが{dup:.0%}あります"
            f"（実効約{eff}fps"
            + ("、20%の採用上限超え" if dup>0.20 else "")
            + "）。最終フォールバック"
            "（従来方式）のため撮り直さず、描画時の"
            "重複除去で使います（QA不合格として記録）")
    from .camera_diagnostics import TAKE_FREEZE_RUN_MAX
    freeze=dup_qa.get("duplicate_longest_run")
    if freeze is not None and freeze>=TAKE_FREEZE_RUN_MAX:
        dup_qa["freeze_accepted_over_limit"]=True
        dup_qa["final_fallback_accepted"]=True
        progress(
            f"警告：{shot_id}に静止フレームが最長{freeze}"
            "フレーム連続しています。最終フォールバック"
            "（従来方式）のためこのまま使います"
            "（QA不合格として記録）")
    dark_qa=info.get("dark_qa") or {}
    if dark_qa.get("buried_dark"):
        dark_qa["accepted_over_limit"]=True
        dark_qa["final_fallback_accepted"]=True
        progress(
            f"警告：{shot_id}に暗いフレームが連続しています"
            "（カメラが地形に埋まった疑い）。最終"
            "フォールバック（従来方式）のため撮り直さず"
            "このまま使います（QA不合格として記録）")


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


def validate_take(take,raw,request,ffmpeg,ffprobe,progress=lambda s:None,
                  duplicate_reject_ratio=None):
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
    # fix63 combined QA: one cheap decode for duplicate /
    # dark / kill-localised flicker / whole-window glitch
    # count, glitches repaired by neighbour replacement.
    # fix64: conventional validation is NOT strict -- this
    # is the final fallback tier for duplicate/dark (accepted
    # with warnings by the caller), while flicker/glitch-
    # remaining/unmeasured still raise PlanError.  No
    # separate full decode check (QA decode covers window).
    kill_frames=[int(round((float(k.time)-float(request.start))
                           *FPS)) for k in request.kills]
    qa=_qa_and_repair_take(
        raw,ffmpeg,start_frame=int(round(correction*FPS)),
        frame_count=n,kill_frames=kill_frames,
        progress=progress,label="",
        duplicate_reject_ratio=duplicate_reject_ratio)
    duplicate_qa=qa["duplicate_qa"];dark_qa=qa["dark_qa"]
    flicker_qa=qa["flicker_qa"];glitch_qa=qa["glitch_qa"]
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
            "flicker_qa":flicker_qa,
            "glitch_qa":glitch_qa,
            "strict_gate":qa.get("strict_gate"),
            "dedup_qa":qa.get("dedup_qa"),
            "degraded":bool(qa.get("degraded")),
            "degraded_reasons":qa.get("degraded_reasons"),
            "phase_timings":qa["phase_timings"]}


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


def _raise_if_camera_qa_failed(distance_diag,shot_id):
    """PlanError on HARD camera QA failure; degraded dict on
    soft-only failure; None when the solve passed.

    fix64: a known-bad solve raised before filming.
    fix73 (PC 2026-12-15 13:16): one soft velocity_change
    violation, with conventional fallback banned (fix72),
    truncated shots 2-5 into a 2.6s video.  Soft-only
    violations (motion smoothness under the hard ceiling,
    after gentler re-solves in sequence_capture) now keep
    the shot as degraded -- filmed, with weaker
    presentation after capture -- and return the verdict
    for diagnostics.  Hard framing violations (pitch /
    occupancy / centre / dark, or motion over the hard
    ceiling) still raise; the gate summary rides on the
    exception as ``camera_qa``."""
    if not isinstance(distance_diag,dict) or \
            not distance_diag.get("qa_failed"):
        return None
    gate=distance_diag.get("qa_gate") or {}
    violations=gate.get("violations") or []
    kinds={}
    for row in violations:
        if isinstance(row,dict):
            kinds[row.get("check")]=kinds.get(
                row.get("check"),0)+1
    kind_text="／".join(f"{k}×{v}" for k,v in kinds.items()
                        if k) or "詳細不明"
    hard=gate.get("hard_violation_count")
    if hard is None:
        hard=sum(1 for row in violations
                 if isinstance(row,dict)
                 and row.get("severity")=="hard")
        # Legacy diag without severity: treat as hard
        # (never silently film an unclassified failure).
        if violations and not any(
                isinstance(row,dict) and "severity" in row
                for row in violations):
            hard=len(violations)
    summary={"qa_failed":True,
             "qa_gate":{k:gate.get(k) for k in (
                 "passed","degraded","hard_violation_count",
                 "soft_violation_count","violation_count",
                 "violations","keys_checked","dark_ratio")},
             "qa_attempts":distance_diag.get("qa_attempts")}
    if not hard:
        return {"degraded":True,
                "reason":(f"{shot_id}：カメラQA soft違反"
                          f"（{kind_text}）のため弱い演出で"
                          "このショットを残します"),
                **summary}
    exc=PlanError(
        f"{shot_id}：カメラQAゲート不合格"
        f"（違反{gate.get('violation_count')}件：{kind_text}、"
        "再解決済み）。QA不合格のキーフレームでは撮影せず、"
        "従来方式へ切り替えます")
    exc.camera_qa=summary
    raise exc


def _build_take_sequence(api,player,tpl,req,stop,progress,
                         trajectory_cache=None,finale=False,
                         players=None,kill_distance_floor=None,
                         shot=None):
    """Sample trajectory and build sequence keyframes.

    Shared by conventional sequence filming and game-side
    recording, so both use identical camera work.  fix63
    complete caching: the target trajectory, every victim
    track, and the built sequence itself are cached per shot
    window in ``trajectory_cache`` -- a retry, a mode switch,
    or another angle of the same shot never re-runs the
    realtime sampling pass or the keyframe solve for identical
    parameters.  Phase timings are recorded in the info.
    fix64: a qa_failed solve raises PlanError (cached solves
    included, so a mode switch does not re-solve or slip
    through); callers fall back to conventional filming.
    ``shot`` is the planner shot dict when the caller has it:
    its AA windows are passed to build_sequence_keyframes so
    the camera pushes in only during AA rushes in the actual
    filming.  Paths without a shot pass shot=None, which
    keeps the conventional (no-AA) solve.
    Returns (sequence, info_partial)."""
    from .sequence_capture import (
        CAMERA_CURVE_PRESETS,
        SEQUENCE_FOV_MAX_DEG, SEQUENCE_FOV_MIN_DEG,
        SEQUENCE_UNVERIFIED_NOTE_JA,
        aa_windows_from_plan_shot,
        build_sequence_keyframes, choose_camera_curve_preset,
        keyframe_smoothness, make_camera_plan,
        sample_target_trajectory,
        victim_framing_stats, KILL_DISTANCE_FLOOR,
        MIN_ELEVATION_DEG)
    aa_windows=(aa_windows_from_plan_shot(shot)
                if shot is not None else None)
    started=time.monotonic()
    cache=trajectory_cache if trajectory_cache is not None else {}
    cache_key=(req.shot_id,round(req.start,6),round(req.end,6))
    entry=cache.get(cache_key)
    trajectory_shared=entry is not None
    sampling_seconds=0.0
    if entry is not None:
        samples=entry["samples"]
        initial_offset=entry["initial_offset"]
        victim_tracks=entry["victim_tracks"]
        victim_fallback=entry["victim_fallback"]
        progress(f"{req.shot_id}：対象の軌道は撮影済みテイクと"
                 "共有します（再サンプリングしません）")
        _restore_manual_camera(api,player,progress)
    else:
        progress(f"{req.shot_id}：キーフレーム撮影のため対象の軌道を"
                 "事前に読み取ります（2パス撮影）")
        victim_fallback=None
        sample_started=time.monotonic()
        try:
            initial_offset=_attach_for_sampling(api,player)
            samples=sample_target_trajectory(
                api,req.start,req.end,stop=stop,progress=progress)
            victim_tracks=[]
            seen_victims=set()
            for kill in req.kills:
                victim_name=getattr(kill,"victim","")
                if getattr(kill,"role",None)=="death":
                    continue
                if norm(victim_name) in seen_victims:
                    continue
                seen_victims.add(norm(victim_name))
                lo=max(req.start,float(kill.time)-2.0)
                hi=min(req.end,float(kill.time)+2.5)
                # Victim tracks are cached by victim+window too:
                # another shot/angle covering the same kill
                # window reuses the sampled track.
                victim_key=("victim",norm(victim_name),
                            round(lo,6),round(hi,6))
                if victim_key in cache:
                    victim_tracks.append(
                        (float(kill.time),cache[victim_key]))
                    continue
                vplayer=_victim_player(players,victim_name)
                if vplayer is None:
                    pos=_kill_event_position(kill)
                    if pos is not None:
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
                    track=sample_target_trajectory(
                        api,lo,hi,stop=stop,
                        progress=lambda *_:None)
                    cache[victim_key]=track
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
                        victim_tracks.append(
                            (float(kill.time),
                             [(lo,pos),(hi,pos)]))
                        victim_fallback="event_coordinates"
                    else:
                        victim_fallback="widen_distance"
                    progress(f"{req.shot_id}：被害者位置の読み取りに"
                             f"失敗（{exc}）。対象中心で撮影します")
        finally:
            _restore_manual_camera(api,player,progress)
        sampling_seconds=round(time.monotonic()-sample_started,3)
        entry={"samples":samples,
               "initial_offset":initial_offset,
               "victim_tracks":victim_tracks,
               "victim_fallback":victim_fallback,
               "sequences":{}}
        cache[cache_key]=entry
    curve_preset=choose_camera_curve_preset(
        finale=finale,kill_count=len(req.kills))
    min_elev=(MIN_ELEVATION_DEG
              if float(getattr(tpl,"third_elev",38.) or 38.)>=30.
              else None)
    floor=(KILL_DISTANCE_FLOOR if kill_distance_floor is None
           else kill_distance_floor)
    # Victim position unknown: raise the kill distance floor
    # (one place, in the solver) so killer+victim are likelier
    # both in frame, instead of a distance multiplier.
    if victim_fallback=="widen_distance" and not victim_tracks:
        floor=max(float(floor),1050.0)
        if min_elev is not None:
            min_elev=max(min_elev,44.0)
    # Built-sequence cache: identical shot+camera parameters
    # (retry / mode switch) reuse the solve verbatim.
    seq_key=(curve_preset,min_elev,float(floor),
             getattr(tpl,"style",None),
             getattr(tpl,"third_dist",None),
             getattr(tpl,"third_elev",None),
             getattr(tpl,"third_yaw",None),
             getattr(tpl,"motion_arc",None),
             getattr(tpl,"motion_dolly",None),
             getattr(tpl,"motion_profile",None),
             getattr(tpl,"intensity",None),
             repr(getattr(tpl,"scene_keyframes",None)),
             getattr(tpl,"smart_composition",None),
             getattr(tpl,"yaw_sweep",None),
             getattr(tpl,"elev_start",None),
             getattr(tpl,"elev_end",None),
             bool(finale),
             repr(aa_windows))
    cached_seq=entry["sequences"].get(seq_key)
    if cached_seq is not None:
        sequence,info=cached_seq
        # fix64: a cached hard-QA-failed solve must raise
        # again, not slip through on the mode switch.
        # fix73: soft-only returns the degraded verdict.
        degraded=_raise_if_camera_qa_failed(
            info.get("effective_distance"),req.shot_id)
        info=dict(info)
        if degraded:
            info["camera_qa_degraded"]=degraded
            progress(degraded["reason"])
        info["trajectory_shared"]=True
        info["sequence_cache_hit"]=True
        info["phase_timings"]={
            "trajectory_sampling_seconds":0.0,
            "keyframe_build_seconds":0.0,
            "sequence_build_total_seconds":round(
                time.monotonic()-started,3)}
        progress(f"{req.shot_id}：キーフレームは作成済みのものを"
                 "再利用します（再計算しません）")
        return sequence,info
    plan=make_camera_plan(tpl,player,list(req.kills),req.start,
                          req.end,initial_offset=initial_offset)
    framing=victim_framing_stats(samples,victim_tracks)
    build_started=time.monotonic()
    distance_diag={}
    sequence=build_sequence_keyframes(
        samples,plan,req.start,req.end,preset=curve_preset,
        victim_tracks=victim_tracks or None,
        min_elevation_deg=min_elev,
        kill_times=[float(k.time) for k in req.kills
                    if getattr(k,"role",None)=="kill"] or None,
        diagnostics=distance_diag,
        kill_distance_floor=floor,
        aa_windows=aa_windows)
    build_seconds=round(time.monotonic()-build_started,3)
    # fix64: qa_failed raises below, after caching, so the
    # conventional-sequence retry hits the cache and raises
    # immediately into per-frame filming instead of re-solving.
    qa_failed=bool(distance_diag.get("qa_failed"))
    eff=distance_diag.get("effective_distance") or {}
    occ=distance_diag.get("effective_occupancy") or {}
    progress(f"{req.shot_id}：キーフレームを準備しました"
             f"（位置{len(sequence.get('cameraPosition') or [])}点、"
             f"カメラ曲線："
             f"{CAMERA_CURVE_PRESETS[curve_preset]['label_ja']}、"
             f"実効距離{eff.get('min',0):.0f}〜"
             f"{eff.get('max',0):.0f}（平均{eff.get('mean',0):.0f}）、"
             f"占有率{occ.get('min',0):.0%}〜{occ.get('max',0):.0%}、"
             "撮影開始時に1回だけ送信します）。")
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
          "sequence_cache_hit":False,
          "victim_framing":framing,
          "min_elevation_deg":min_elev,
          "kill_distance_floor":floor,
          "fov_band_deg":[SEQUENCE_FOV_MIN_DEG,
                          SEQUENCE_FOV_MAX_DEG],
          "victim_sampling_fallback":victim_fallback,
          "aa_windows":aa_windows,
          "effective_distance":distance_diag,
          "phase_timings":{
              "trajectory_sampling_seconds":sampling_seconds,
              "keyframe_build_seconds":build_seconds,
              "sequence_build_total_seconds":round(
                  time.monotonic()-started,3)}}
    entry["sequences"][seq_key]=(sequence,info)
    if qa_failed:
        degraded=_raise_if_camera_qa_failed(
            distance_diag,req.shot_id)
        if degraded:
            info["camera_qa_degraded"]=degraded
            progress(degraded["reason"])
    return sequence,info


def conventional_fallback_allowed(env=None):
    """fix72 (Qwen/Aimin): conventional filming is external
    screen capture and can show the desktop when the replay
    is not fullscreen.  Opt-in only via
    MONTAGE_ALLOW_CONVENTIONAL_FALLBACK=1; otherwise a
    game-side recording failure is an error/skip, never a
    desktop-contaminated take."""
    src=os.environ if env is None else env
    return str(src.get(
        "MONTAGE_ALLOW_CONVENTIONAL_FALLBACK","0"))=="1"


def _record_conventional(api,backend,source,player,tpl,req,raw,
                         stop,progress):
    """Conventional filming through the fix66 send throttle.

    Replaces raw 60Hz pose writes (2357: the writes load the
    client/capture path, effective 10-42fps, duplicates
    34-82%) with 15-30Hz throttled + micro-change-skipped
    sends (MONTAGE_CAMERA_SEND_HZ, default 20, 0=off).
    Returns (take, camera_send_diagnostics)."""
    from .sequence_capture import ThrottledCameraProxy
    proxy=ThrottledCameraProxy(api)
    take=backend.record(proxy,source,player,tpl,req.start,
                        req.end,list(req.kills),raw,stop,
                        progress,backend.audio_factory)
    return take,proxy.diagnostics


def _record_with_sequence(api,backend,source,player,tpl,req,raw,stop,
                          progress,trajectory_cache=None,finale=False,
                          players=None,kill_distance_floor=None,
                          shot=None):
    """Film one shot, preferring keyframe (sequence) camera.

    The proxy clears the selection and POSTs the sequence
    exactly once at shot start (first director pose write),
    never clears/re-posts it mid-shot, and drops pose writes
    for the whole shot.  Afterwards the sequence is cleared
    and the saved selection restored.  Any failure falls back
    to conventional per-frame filming.
    Returns (take, sequence_info)."""
    from .sequence_capture import (
        SEQUENCE_UNVERIFIED_NOTE_JA, SequenceApiProxy,
        clear_sequence, sequence_enabled)
    if not sequence_enabled():
        # Conventional camera cannot aim at the midpoint; widen
        # so killer+victim are likelier both in frame (fix48).
        if any(getattr(k,"role",None)=="kill" for k in req.kills):
            tpl.third_dist=max(float(getattr(tpl,"third_dist",1400.)),1500.)
            tpl.third_elev=max(float(getattr(tpl,"third_elev",38.)),44.)
        take,camera_send=_record_conventional(
            api,backend,source,player,tpl,req,raw,stop,progress)
        return take,{"mode":"conventional","reason":"disabled_by_env",
                     "unverified":False,
                     "camera_send":camera_send}
    sequence_info={}
    try:
        sequence,info=_build_take_sequence(
            api,player,tpl,req,stop,progress,
            trajectory_cache=trajectory_cache,finale=finale,
            players=players,
            kill_distance_floor=kill_distance_floor,shot=shot)
        proxy=SequenceApiProxy(api,sequence)
        record_started=time.monotonic()
        try:
            take=backend.record(proxy,source,player,tpl,req.start,
                                req.end,list(req.kills),raw,stop,
                                progress,backend.audio_factory)
        finally:
            try:
                clear_sequence(api)
            except Exception:
                pass
            try:
                if not proxy.restore_selection():
                    _restore_manual_camera(api,player,progress)
            except Exception:
                _restore_manual_camera(api,player,progress)
        if proxy.sequence_posts!=1:
            # The director never wrote a pose while playing,
            # so the sequence was never POSTed and this take
            # is not sequence footage.  Do not label it
            # mode="sequence": raise into the conventional
            # fallback below, which re-films and records
            # mode="conventional_fallback" with this reason.
            raise RuntimeError(
                "sequenceがPOSTされませんでした"
                f"（sequence_posts={proxy.sequence_posts}）")
        info=dict(info)
        timings=dict(info.get("phase_timings") or {})
        timings["recording_seconds"]=round(
            time.monotonic()-record_started,3)
        info["phase_timings"]=timings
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
            tpl.third_dist=max(float(getattr(tpl,"third_dist",1400.)),1500.)
            tpl.third_elev=max(float(getattr(tpl,"third_elev",38.)),44.)
        progress(f"{req.shot_id}：キーフレーム撮影が使えなかったため"
                 f"従来方式で撮影します（理由：{exc}）")
        take,camera_send=_record_conventional(
            api,backend,source,player,tpl,req,raw,stop,progress)
        fallback={"mode":"conventional_fallback","unverified":True,
                  "note_ja":SEQUENCE_UNVERIFIED_NOTE_JA,
                  "reason":str(exc),
                  "camera_send":camera_send}
        if isinstance(getattr(exc,"camera_qa",None),dict):
            # fix64: qa_failed solve -> this per-frame take is
            # the final fallback; keep the gate verdict.
            fallback["camera_qa"]=exc.camera_qa
        return take,fallback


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


def _write_take_audio(wav,seconds,ffmpeg,recording,sync,
                      match_start,progress,*,diag=None,
                      external=False,pre_roll=0.0,
                      retime_factor=None):
    """Take WAV, game audio first (fix70 ddagrab-centred).

    External capture records game audio separately
    (WASAPI loopback / dshow, see
    game_recording.start_game_audio_capture); when that
    WAV exists it is trimmed by the same offset as the
    video (play_offset + pre-roll) and tempo-matched to a
    retimed video, so the take carries real game sound
    for the renderer's gated game-audio mix.  Any failure
    falls back to the dor.gg extract / silence path with
    the reason recorded -- never silent."""
    game_audio=(diag or {}).get("game_audio") or {}
    src=game_audio.get("path")
    if external and src and game_audio.get("source") not in (
            None,"none") and Path(src).is_file() \
            and Path(src).stat().st_size>44:
        try:
            from .game_recording import extract_audio_segment
            offset=float((diag or {}).get(
                "play_offset_seconds") or 0.0)+float(pre_roll)
            factor=float(retime_factor or 1.0)
            # Video timestamps scale by factor; audio must
            # scale the same way (atempo = 1/factor).
            tempo=(1.0/factor if factor>0 else 1.0)
            extract_audio_segment(
                ffmpeg,src,wav,offset,seconds,tempo=tempo)
            with wave.open(str(wav),"rb") as reader:
                got=reader.getnframes()/reader.getframerate()
            if got>=float(seconds)-0.10:
                return {"source":"external_capture_game_audio",
                        "capture_source":game_audio.get("source"),
                        "device":game_audio.get("device"),
                        "seconds":round(got,6),
                        "offset_seconds":round(offset,6),
                        "tempo":round(tempo,6)}
            raise PlanError(
                f"ゲーム音が短すぎます（{got:.2f}秒）")
        except Exception as exc:
            progress("ゲーム音を切り出せなかったため"
                     f"録画音声/無音で補います（理由：{exc}）")
    return _write_game_take_wav(
        wav,seconds,ffmpeg,recording,sync,match_start,
        progress)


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
    # fix68 native rate: a probe-passing variant may run at
    # 30-50 effective fps, so frames/fps need not equal the
    # 60fps plan -- duration in seconds is the invariant.
    from .game_recording import MIN_EFFECTIVE_FPS
    measured_seconds=frames/fps if fps else 0.0
    # fix69: a retimed take's container fps is scaled by
    # 1/ratio (A: 45.6fps -> 35.3fps after stretching to the
    # expected duration); the smoothness gate is the
    # pre-retime effective fps from probe evidence.
    probe_eff=0.0
    if isinstance(probe_evidence,dict):
        try:probe_eff=float(probe_evidence.get("effective_fps") or 0)
        except (TypeError,ValueError):probe_eff=0.0
    if not (max(fps,probe_eff)>=MIN_EFFECTIVE_FPS
            and abs(measured_seconds-d)<=max(0.35,d*0.02)
            and v.get("codec_name")=="h264"):
        raise PlanError(
            f"ゲーム側録画フレーム数/速度HOLD：実測{frames}フレーム／"
            f"{fps:.3f}fps（{measured_seconds:.2f}秒、期待{d:.2f}秒・"
            f"実効{MIN_EFFECTIVE_FPS:.0f}fps以上）、"
            f"コーデック{v.get('codec_name')}（期待h264）")
    # fix64 strict QA: buried-dark / duplicate>5% / freeze /
    # flicker / glitch-remaining all reject to conventional
    # filming (mode switch, no same-mode retake).  A game-side
    # take is never accepted over limit.
    kill_frames=[int(round((float(k.time)-float(req.start))*fps))
                 for k in req.kills]
    qa=_qa_and_repair_take(
        raw,ffmpeg,start_frame=0,frame_count=frames,
        kill_frames=kill_frames,progress=progress,
        label="ゲーム側録画",reject_dark=True,strict=True)
    duplicate_qa=qa["duplicate_qa"];dark_qa=qa["dark_qa"]
    flicker_qa=qa["flicker_qa"];glitch_qa=qa["glitch_qa"]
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
        frames=frames,expected_frames=round(d*fps),fps=fps,
        duplicate_ratio=dup_ratio,
        width=v.get("width"),height=v.get("height"),
        duration=measured_seconds,expected_seconds=d,
        audio_seconds=audio_seconds,
        retime_applied=bool((probe_evidence or {}).get(
            "retime_required")) if isinstance(
                probe_evidence,dict) else False)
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
            "take_duration_seconds":round(measured_seconds,6),
            "expected_duration_seconds":round(d,6),
            "duration_overhead_seconds":round(measured_seconds-d,6),
            "native_audio_seconds":audio_seconds,
            "native_audio_rate":rate,"native_audio_offset":0.0,
            "native_audio":("EXTERNAL_CAPTURE_GAME_AUDIO" if (audio_info or {}).get("source")=="external_capture_game_audio" else "GAME_RECORDING_NO_AUDIO_FALLBACK"),
            "audio_fallback":audio_info,
            "visual_subject_qa":"NOT_RUN",
            "camera_diagnostics":None,
            "duplicate_qa":duplicate_qa,
            "dark_qa":dark_qa,
            "flicker_qa":flicker_qa,
            "glitch_qa":glitch_qa,
            "strict_gate":qa.get("strict_gate"),
            "dedup_qa":qa.get("dedup_qa"),
            "degraded":bool(qa.get("degraded")),
            "degraded_reasons":qa.get("degraded_reasons"),
            "phase_timings":qa["phase_timings"],
            "duplicate_target_ratio":DUPLICATE_TARGET_RATIO,
            "duplicate_within_target":(
                dup_ratio is not None
                and dup_ratio<DUPLICATE_TARGET_RATIO),
            "self_score":self_score,
            "kill_frames_in_take":kill_frames,
            "game_recording_probe":probe_evidence}


def _record_game_side_once(api,player,tpl,req,raw,stop,progress,
                      ffmpeg,ffprobe,trajectory_cache=None,
                      finale=False,players=None,recording=None,
                      sync=None,kill_distance_floor=None,
                      shot=None,variant=None):
    """Film one take game-side (lolnam方式, fix51 primary).

    Sequence keyframes (same camera work as conventional
    sequence filming) are POSTed, then /replay/recording
    records frame-stepped at 1920x1080/60.  The webm is
    probed and converted to the renderer's MP4 shape; audio
    WAV comes from the dor recording extract or silence.
    Raises on any failure -- camera qa_failed, probe
    duration_ratio outside [0.70, 1.15] or effective fps
    <30 (discarded; inside the band a setpts retime by
    1/ratio restores the expected duration, fix69), strict
    take QA -- and the
    caller falls back to the conventional take and records
    the reason.  State (sequence, recording, manual camera)
    is always restored.  Returns the validate info dict."""
    from .game_recording import (DURATION_RATIO_ACCEPT_MAX,
                                 DURATION_RATIO_ACCEPT_MIN,
                                 duration_ratio_acceptable,
                                 classify_game_recording_failure,
                                 convert_game_recording,
                                 preroll_window,
                                 record_external_capture,
                                 preserve_failed_webm,
                                 probe_game_recording,
                                 record_game_take,
                                 variant_experiment)
    from .sequence_capture import (clear_camera_selection,
                                   clear_sequence, post_sequence,
                                   restore_camera_selection,
                                   sequence_enabled)
    if not sequence_enabled():
        raise PlanError(
            "キーフレーム撮影が無効なためゲーム側録画の"
            "カメラが成立しません")
    total_started=time.monotonic()
    sequence,seq_info=_build_take_sequence(
        api,player,tpl,req,stop,progress,
        trajectory_cache=trajectory_cache,finale=finale,
        players=players,kill_distance_floor=kill_distance_floor,
        shot=shot)
    external=bool((variant or {}).get("external_capture"))
    webm=raw.with_name(raw.stem+("-external.mp4" if external
                                 else "-game.webm"))
    for partial in (webm,raw,raw.with_suffix(".wav")):
        try:partial.unlink()
        except FileNotFoundError:pass
    diag=None;evidence=None;expected=req.expected_frames/FPS
    # fix69 Gemini: 0.75s pre/post-roll, trimmed after
    # retime so start/end instability lands in the roll.
    record_start,record_end,pre_roll,post_roll=preroll_window(
        req.start,req.end)
    record_expected=record_end-record_start
    experiment=variant_experiment(variant) if variant else {}
    expected_ratio=experiment.get("expected_ratio") or 1.0
    timings=dict(seq_info.get("phase_timings") or {})
    convert_diag={}
    try:
        saved_selection=None
        record_started=time.monotonic()
        try:
            # fix63: clear the selection entirely before
            # recording (selectionName="", cameraAttached=
            # False, cameraMode="fps" -- no top+selection left
            # to fight the sequence), POST the sequence exactly
            # once, and never clear/re-post it mid-shot.  A
            # failed clear raises into the conventional
            # fallback instead of filming a known conflict.
            saved_selection=clear_camera_selection(api)
            # 本命: sequence一括のみ（カメラ送信なし競合回避）
            post_sequence(api,sequence)
            if external:
                diag=record_external_capture(
                    api,ffmpeg,str(webm),
                    record_start,record_end,
                    stop=stop,progress=progress)
            else:
                diag=record_game_take(api,str(webm),
                                      record_start,record_end,
                                      stop=stop,
                                      progress=progress,
                                      variant=variant)
        finally:
            timings["recording_seconds"]=round(
                time.monotonic()-record_started,3)
            try:
                clear_sequence(api)
            except Exception:
                pass
            try:
                if not restore_camera_selection(
                        api,saved_selection):
                    _restore_manual_camera(api,player,progress)
            except Exception:
                _restore_manual_camera(api,player,progress)
        _cancel(stop)
        probe_started=time.monotonic()
        evidence=probe_game_recording(
            webm,ffprobe,expected_seconds=record_expected,
            width=experiment.get("width") or 1920,
            height=experiment.get("height") or 1080,
            expected_ratio=expected_ratio,
            measure_frame_intervals=True,
            trim_accept=external)
        evidence["preroll_seconds"]=pre_roll
        evidence["postroll_seconds"]=post_roll
        evidence["shot_expected_seconds"]=expected
        timings["probe_seconds"]=round(
            time.monotonic()-probe_started,3)
        # fix64/fix69 defence in depth: probe already
        # discards a ratio-abnormal take, but never let any
        # evidence shape (stale/mocked/other caller) reach
        # convert with retime compression of a multi-x take.
        # Inside [0.70, 1.15] the retime factor is 1/ratio.
        ratio=evidence.get("duration_ratio")
        if ratio is None:
            try:
                ratio=(float(evidence["duration"])
                       /float(evidence.get(
                           "expected_seconds")
                           or record_expected))
            except (KeyError,TypeError,ValueError,
                    ZeroDivisionError):
                ratio=None
        normalized=evidence.get("duration_ratio_normalized")
        if normalized is None and ratio is not None:
            normalized=float(ratio)/float(expected_ratio)
        if not duration_ratio_acceptable(normalized) \
                and not evidence.get("trim_accepted"):
            exc=PlanError(
                "ゲーム側録画の長さが違います"
                "（duration_ratio異常）: duration比="
                f"{ratio}倍、正規化{normalized}倍（許容"
                f"{DURATION_RATIO_ACCEPT_MIN:.2f}〜"
                f"{DURATION_RATIO_ACCEPT_MAX:.2f}倍）。"
                "retimeで圧縮して使わず破棄し、従来方式へ"
                "切り替えます")
            exc.evidence=dict(evidence)
            raise exc
        retime_factor=evidence.get("retime_factor")
        if retime_factor is None and ratio:
            retime_factor=1.0/float(ratio)
        # Trimming the roll needs the retimed timeline even
        # when the ratio itself was exact.
        retime=bool(evidence.get("retime_required")
                    or pre_roll or post_roll)
        # fix63 pipeline: conversion and the audio WAV are
        # independent, so they run in parallel; validation
        # (which needs both) follows.
        from concurrent.futures import ThreadPoolExecutor
        convert_started=time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            convert_future=pool.submit(
                convert_game_recording,ffmpeg,webm,raw,
                retime=retime,retime_factor=retime_factor,
                expected_ratio=expected_ratio,
                trim_start_seconds=(
                    pre_roll
                    + float((diag or {}).get(
                        "play_offset_seconds") or 0.0)
                    * float(retime_factor or 1.0)
                    if external else pre_roll),
                trim_duration_seconds=expected,
                scale_width=(1920 if experiment.get("width")
                             and not external else None),
                scale_height=(1080 if experiment.get("height")
                              else None),
                diagnostics=convert_diag)
            audio_future=pool.submit(
                _write_take_audio,raw.with_suffix(".wav"),
                expected,ffmpeg,recording,sync,req.start,
                progress,diag=diag,external=external,
                pre_roll=pre_roll,
                retime_factor=retime_factor)
            convert_future.result()
            audio_info=audio_future.result()
        timings["convert_audio_parallel_seconds"]=round(
            time.monotonic()-convert_started,3)
        timings["convert_seconds"]=convert_diag.get(
            "convert_seconds")
        validate_started=time.monotonic()
        info=_validate_game_take(raw,req,ffmpeg,ffprobe,evidence,
                                 audio_info,progress)
        timings["validate_seconds"]=round(
            time.monotonic()-validate_started,3)
        timings.update(info.get("phase_timings") or {})
        timings["take_total_seconds"]=round(
            time.monotonic()-total_started,3)
        info["phase_timings"]=timings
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
                    "expected_seconds"),
                expected_ratio=probe_evidence.get(
                    "expected_ratio") or 1.0)
        for key in ("wait_seconds","completion_basis",
                    "output_bytes"):
            failed_diag.setdefault(
                key,"" if key=="completion_basis" else 0)
        if isinstance(getattr(exc,"camera_qa",None),dict):
            failed_diag["camera_qa"]=exc.camera_qa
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
                recording_variant=(variant or {}).get("name"),
                retime_applied=bool(evidence.get("retime_required")),
                retime_factor=evidence.get("retime_factor"),
                preroll_seconds=pre_roll,
                postroll_seconds=post_roll,
                codec_used=(diag or {}).get("codec_used"),
                codec_fallback=(diag or {}).get(
                    "codec_fallback"),
                frame_cap=(diag or {}).get("frame_cap"),
                capture_backend=(diag or {}).get(
                    "capture_backend"),
                capture_fallback=(diag or {}).get(
                    "capture_fallback"),
                game_audio=(diag or {}).get("game_audio"),
                trim_accepted=bool(
                    evidence.get("trim_accepted")),
                duplicate_target_ratio=info.get(
                    "duplicate_target_ratio"),
                duplicate_within_target=info.get(
                    "duplicate_within_target"),
                duplicate_ratio=(info.get("duplicate_qa") or {}).get(
                    "duplicate_ratio"),
                self_score=info.get("self_score"),
                kill_frames_in_take=info.get("kill_frames_in_take"),
                audio_fallback=audio_info.get("source"),
                convert=convert_diag,
                phase_timings=info.get("phase_timings"))
    info["game_recording"]=diag
    try:
        webm.unlink()
    except OSError:
        pass
    dup=(info.get("duplicate_qa") or {}).get("duplicate_ratio")
    if evidence.get("trim_accepted"):
        progress(f"{req.shot_id}：外部キャプチャの長さの比が"
                 f"{evidence.get('duration_ratio')}倍のため、"
                 "余分をカットして使います"
                 f"（実測{evidence.get('duration')}秒/"
                 f"{evidence.get('frames')}フレーム、"
                 f"実効{evidence.get('effective_fps'):.1f}fps）")
    if evidence.get("retime_required"):
        progress(f"{req.shot_id}：ゲーム側録画の長さの比が"
                 f"{evidence.get('duration_ratio')}倍"
                 "（許容0.70〜1.15倍内）のため、retime倍率"
                 f"{evidence.get('retime_factor')}で期待尺に"
                 "合わせて使います"
                 f"（実測{evidence.get('duration')}秒/"
                 f"{evidence.get('frames')}フレーム、"
                 f"期待{expected:.2f}秒）")
    progress(f"{req.shot_id}：ゲーム側録画で撮影しました"
             f"（{evidence['frames']}フレーム、"
             f"重複フレーム{dup:.0%}）" if dup is not None else
             f"{req.shot_id}：ゲーム側録画で撮影しました")
    return info



def _record_game_side(api,player,tpl,req,raw,stop,progress,
                      ffmpeg,ffprobe,trajectory_cache=None,
                      finale=False,players=None,recording=None,
                      sync=None,kill_distance_floor=None,
                      shot=None,variant_selector=None):
    """fix68: try recording variants on this shot in order.

    本命) external FFmpeg ddagrab+NVENC capture + separate
       game-audio recording (WASAPI loopback), Replay API
       camera only (sequence bulk), FrameCap=60 (Qwen/Aimin
       fix70; gdigrab is the in-variant fallback, OBS unused,
       half-speed recording rejected by Aimin)
    A) no framesPerSecond + enforce=false + lossless=false
    B) fps60, C) fps30 (lossless=false fixed, Gemini)
    D) 720p under A conditions (upscaled on convert)
    F) A + game.cfg FrameCap=60/VSync off, cfg restored
       after recording (Qwen)
    All: h264 codec preferred, webm fallback on refusal;
    0.75s pre/post-roll trimmed after retime.

    Probe pass = duration_ratio in [0.70, 1.15] (retimed
    by 1/ratio to the expected duration, fix69), or an
    over-long external take trimmed of its excess tail
    (fix70), and effective fps >=30; >=50 is preferred and the best
    passing take is the highest effective fps.  During
    initial selection
    a 30-50 pass is kept as a candidate while the remaining
    variants are tried for a better take, then the best
    passing variant is adopted for the session.  One failed
    variant never abandons game-side recording -- only all
    variants failing (selector exhausted) falls back to
    conventional filming.  Camera-solve qa_failed and user
    cancel abort immediately without counting as variant
    failures.  Conventional fallback duplicate handling is
    unchanged (caller)."""
    import shutil
    from .game_recording import (PREFERRED_EFFECTIVE_FPS,
                                 RecordingVariantSelector,
                                 probe_verdict)
    selector=variant_selector or RecordingVariantSelector()
    initial_selection=selector.adopted is None
    candidates=[]  # (effective_fps, variant, info, mp4, wav)
    errors=[]
    def cleanup_attempt():
        for failed in (raw,raw.with_suffix(".wav"),
                       raw.with_name(raw.stem+"-game.webm")):
            try:failed.unlink()
            except OSError:pass
    def discard_candidates(keep=None):
        for _eff,_var,_info,mp4,wav in candidates:
            if keep is not None and mp4==keep:
                continue
            for f in (mp4,wav):
                try:f.unlink()
                except OSError:pass
    for variant in selector.variants_to_try():
        _cancel(stop)
        progress(f"{req.shot_id}：ゲーム側録画バリアント"
                 f"{variant['label']}を試します")
        try:
            info=_record_game_side_once(
                api,player,tpl,req,raw,stop,progress,
                ffmpeg,ffprobe,
                trajectory_cache=trajectory_cache,
                finale=finale,players=players,
                recording=recording,sync=sync,
                kill_distance_floor=kill_distance_floor,
                shot=shot,variant=variant)
        except Exception as exc:
            if str(exc)=="CANCELLED_NO_RETRY" or (
                    stop is not None and stop.is_set()):
                discard_candidates();raise
            if isinstance(getattr(exc,"camera_qa",None),dict):
                discard_candidates();raise
            evidence=getattr(exc,"evidence",None)
            if not evidence:
                diag=getattr(exc,"game_recording_diagnostics",None)
                if isinstance(diag,dict):
                    evidence=diag.get("probe")
            selector.record_trial(variant,evidence=evidence,
                                  error=exc)
            errors.append(exc)
            progress(f"{req.shot_id}：バリアント{variant['label']}"
                     f"は不合格（{exc}）。次の方式を試します")
            cleanup_attempt()
            _restore_manual_camera(api,player,progress)
            continue
        probe=(info.get("game_recording") or {}).get("probe")
        verdict=probe_verdict(probe)
        selector.record_trial(variant,evidence=probe)
        eff=verdict["effective_fps"] or 0.0
        if verdict["preferred"] or not initial_selection:
            selector.adopt(variant["name"])
            discard_candidates()
            if isinstance(info.get("game_recording"),dict):
                info["game_recording"]["variant_selector"]=\
                    selector.diagnostics
            progress(f"{req.shot_id}：録画方式{variant['label']}"
                     f"を採用（実効{eff:.1f}fps）")
            return info
        # Passing but <50 during initial selection: keep the
        # take and try the remaining variants for a better
        # one; the best passing take wins below.
        cand_mp4=raw.with_name(
            raw.stem+f"-variant-{variant['name']}.mp4")
        cand_wav=cand_mp4.with_suffix(".wav")
        shutil.copyfile(raw,cand_mp4)
        shutil.copyfile(raw.with_suffix(".wav"),cand_wav)
        candidates.append((eff,variant,info,cand_mp4,cand_wav))
        progress(f"{req.shot_id}：バリアント{variant['label']}は"
                 f"合格（実効{eff:.1f}fps）。"
                 f"{PREFERRED_EFFECTIVE_FPS:.0f}fps以上を探して"
                 "残りの方式も試します")
        cleanup_attempt()
    if candidates:
        eff,variant,info,cand_mp4,cand_wav=max(
            candidates,key=lambda c:c[0])
        shutil.copyfile(cand_mp4,raw)
        shutil.copyfile(cand_wav,raw.with_suffix(".wav"))
        discard_candidates()
        selector.adopt(variant["name"])
        if isinstance(info.get("game_recording"),dict):
            info["game_recording"]["variant_selector"]=\
                selector.diagnostics
        progress(f"{req.shot_id}：録画方式{variant['label']}を"
                 f"採用（最良、実効{eff:.1f}fps）")
        return info
    selector.mark_exhausted()
    last=errors[-1] if errors else PlanError(
        "ゲーム側録画バリアントがありません")
    exc=PlanError(
        "撮影の全バリアント（本命外部キャプチャ+A〜D+F）が"
        "不合格でした。"
        f"従来方式で撮影します（直近：{last}）")
    diag=getattr(last,"game_recording_diagnostics",None)
    failed=dict(diag) if isinstance(diag,dict) else {}
    failed.update(status="all_variants_failed",
                  variant_selector=selector.diagnostics)
    exc.game_recording_diagnostics=failed
    evidence=getattr(last,"evidence",None)
    if evidence:
        exc.evidence=evidence
    raise exc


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
    scene-chosen camera.  fix63 take merging: a shot that
    already has a normal take filmed in this session gets NO
    dedicated replay-only take -- the normal take is shared
    (session_info["replayonly_shots"][sid]["source"] is
    "normal_take_shared", and capture_shots_with_multiangle()
    hands the normal record over as that shot's replay-only
    take).  4 shots: 14 -> 10 takes.  Together every shot
    still has a 3D take.  A shot whose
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
                                 RecordingVariantSelector,
                                 game_recording_enabled)
    game_primary=game_recording_enabled()
    # fix68: variant trial state for the whole session.
    variant_selector=RecordingVariantSelector()
    # fix56: 3 same-reason failures open the breaker for the
    # rest of this session (0153 wasted 16 takes).  fix64:
    # a duration_ratio abnormality is deterministic, so it
    # opens after ONE failure (see game_recording).
    game_breaker=GameRecordingCircuitBreaker(threshold=3)
    if session_info is not None:
        session_info["game_recording"]={
            "enabled":game_primary,"primary":game_primary,
            "circuit_breaker":game_breaker.diagnostics,
            "variant_selector":variant_selector.diagnostics,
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
            # Replay-only takes (fix63 take merging): only a
            # shot the normal selection does NOT film in this
            # session gets a tolerant dedicated "-replayonly"
            # take.  A normally-filmed shot shares its normal
            # take with the replay-only version (the fix38
            # dedicated closer take for every shot is gone:
            # 4 shots went 14 -> 10 takes).  A normal-take
            # failure truncates/stops the plan, so a shared
            # shot never silently loses its 3D take either.
            replayonly_requests={}
            replayonly_shared={}
            if unified_replayonly:
                normal_styles={req.shot_id:req.style
                               for req,_entry in requests}
                status={}
                for row in handoff.get("shots") or []:
                    if isinstance(row,dict) \
                            and row.get("shot_id") is not None:
                        status[row["shot_id"]]=row
                for shot in shots:
                    sid=shot["shot_id"]
                    if sid in normal_styles:
                        # fix63: share the normal take; do not
                        # film a dedicated replay-only take.
                        replayonly_shared[sid]=normal_styles[sid]
                        if session_info is not None:
                            session_info["replayonly_shots"][sid]={
                                "source":"normal_take_shared",
                                "style":normal_styles[sid]}
                        continue
                    # Dedicated take for a shot with no normal
                    # take.  Camera work carries the
                    # replay-only version (Aimin 2026-12-12;
                    # camera-direction / janetto research):
                    # every shot descends while pushing in,
                    # orbiting slowly in the same direction as
                    # the normal takes (positive arc, angular-
                    # speed cap in bind), on lolnam cinema
                    # when approved.
                    camera_params={
                        "motion_arc":8.0,"motion_dolly":3.0,
                        "motion_profile":"smooth",
                        "intensity":"natural",
                        # fix59: 38 -> 40 (anti-bury floor)
                        "third_elev":40.0,
                        # fix63: replay-only also pulled back
                        # (900 -> 1400, kill floor 800, occupancy
                        # kill 12-20%): 1842 was too close.
                        "third_dist":1400.0,
                        # fix59: elev_end 34 -> 40 (was below
                        # the anti-bury elevation floor)
                        "elev_start":44.0,"elev_end":40.0,
                        # fix63: no directional distance
                        # multipliers (寄り倍率集約・等倍基本).
                        }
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
            # take and its direction takes (the normal take
            # doubles as its replay-only take, fix63);
            # unselected shots film their dedicated
            # replay-only take only.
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
                parts.append(
                    "リプレイのみ用専用"
                    f"{len(replayonly_requests)}テイク"
                    f"＋通常共有{len(replayonly_shared)}テイク")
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
        # fix84: normal takes that failed and will be filled
        # with recording footage (see the except handler);
        # their direction takes are pointless without the
        # normal take, so they are skipped, not filmed.
        recording_fallback_shots=set()
        for i,(req,entry) in enumerate(requests):
            if req.shot_id in recording_fallback_shots \
                    and entry_tolerant(entry) \
                    and entry.get("key")!="replayonly":
                progress(f"{req.shot_id}：通常撮影が使えなかったため"
                         f"追加視点（{entry.get('label') or '追加視点'}）"
                         "も飛ばします（録画映像で補います）")
                continue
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
                # fix63 kill distance floor 800 (replay-only
                # also 800); no dark/duplicate retake state.
                from .sequence_capture import (
                    KILL_DISTANCE_FLOOR,
                    REPLAYONLY_KILL_DISTANCE_FLOOR)
                kill_distance_floor=(
                    REPLAYONLY_KILL_DISTANCE_FLOOR
                    if entry.get("key")=="replayonly"
                    else KILL_DISTANCE_FLOOR)
                force_conventional=False
                sequence_fallback_reason=None
                sequence_info={}
                info=None
                game_fallback=None
                if game_primary and (game_breaker.open
                                     or variant_selector.exhausted):
                    # Circuit breaker open (3x same failure, or
                    # 1x deterministic duration_ratio abnormality
                    # in fix64): do not waste another take.
                    game_fallback={
                        "status":"circuit_open_fallback_to_conventional",
                        "reason":("ゲーム側録画が"
                                  +("決定的な理由（長さの比の異常）で"
                                    "失敗したため"
                                    if game_breaker.opened_immediately
                                    else "同じ理由で"
                                    f"{game_breaker.consecutive}回"
                                    "続けて失敗したため")
                                  +"、このセッションでは以降試さず"
                                  "従来方式で撮影します"
                                  f"（直近：{game_breaker.last_reason}）"),
                        "circuit_breaker":game_breaker.diagnostics,
                        "unverified_on_real_machine":True}
                    progress(f"{req.shot_id}：{game_fallback['reason']}")
                    if not conventional_fallback_allowed():
                        raise PlanError(
                            "ゲーム側録画が使えず、従来方式"
                            "（外部キャプチャ）への切替は禁止"
                            "されています（映り込み防止）。"
                            "フルスクリーン1920x1080で再実行"
                            "してください")
                elif game_primary:
                    try:
                        info=_record_game_side(
                            api,player,tpl,req,raw,stop,progress,
                            ffmpeg,ffprobe,
                            trajectory_cache=trajectory_cache,
                            finale=(req.shot_id==last_shot_id),
                            players=roster_players,
                            recording=project.get("recording"),
                            sync=sync,
                            kill_distance_floor=kill_distance_floor,
                            shot=by_id.get(req.shot_id),
                            variant_selector=variant_selector)
                        game_breaker.record_success()
                        if isinstance(info.get("game_recording"),dict):
                            info["game_recording"][
                                "circuit_breaker"]=\
                                game_breaker.diagnostics
                        _cancel(stop)
                        # fix64: a game-side take is NEVER
                        # accepted over limit.  Strict QA in
                        # _validate_game_take already rejected
                        # duplicate/dark/freeze/flicker; this
                        # guard only trips on a wiring bug.
                        _accept_defect_warnings(
                            info,req.shot_id,progress,
                            final_fallback=False)
                    except Exception as exc:
                        if str(exc)=="CANCELLED_NO_RETRY" or (
                                stop is not None and stop.is_set()):
                            raise
                        info=None
                        # A camera-solve qa_failed is not a
                        # game-recording failure: do not count
                        # it toward the breaker (the next shot's
                        # solve may pass).  Everything else,
                        # including one deterministic
                        # duration_ratio abnormality, counts --
                        # and that one opens the breaker now.
                        camera_qa=getattr(exc,"camera_qa",None)
                        opened=False if isinstance(
                            camera_qa,dict) else \
                            game_breaker.record_failure(exc)
                        # fix56: probe/completion/failed-webm
                        # evidence rides into the fallback record.
                        game_fallback={
                            "status":"fallback_to_conventional",
                            "reason":str(exc),
                            "circuit_breaker":
                                game_breaker.diagnostics,
                            "unverified_on_real_machine":True}
                        if isinstance(camera_qa,dict):
                            game_fallback["camera_qa"]=camera_qa
                        exc_diag=getattr(
                            exc,"game_recording_diagnostics",None)
                        if isinstance(exc_diag,dict):
                            for key,value in exc_diag.items():
                                game_fallback.setdefault(key,value)
                            game_fallback["status"]=\
                                "fallback_to_conventional"
                            game_fallback["reason"]=str(exc)
                        if not conventional_fallback_allowed():
                            for failed in (
                                    raw,raw.with_suffix(".wav"),
                                    raw.with_name(
                                        raw.stem+"-game.webm")):
                                try:failed.unlink()
                                except OSError:pass
                            _restore_manual_camera(
                                api,player,progress)
                            raise PlanError(
                                "ゲーム側録画に失敗したため、"
                                "このショットはスキップされます"
                                f"（従来方式への切替禁止・"
                                f"映り込み防止）: {exc}")
                        progress(
                            f"{req.shot_id}：ゲーム側録画が使えなかった"
                            f"ため従来方式で撮影します（理由：{exc}）")
                        if opened:
                            progress(
                                "ゲーム側録画："
                                +("決定的な失敗（長さの比の異常）"
                                  "のため"
                                  if game_breaker.opened_immediately
                                  else "同じ理由の失敗が"
                                  f"{game_breaker.consecutive}回"
                                  "続いたため")
                                +"、このセッションでは以降"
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
                            take,camera_send=_record_conventional(
                                api,backend,source,player,tpl,req,
                                raw,stop,progress)
                            sequence_info={
                                "mode":"conventional_fallback",
                                "unverified":True,
                                "reason":sequence_fallback_reason,
                                "camera_send":camera_send}
                        else:
                            take,sequence_info=_record_with_sequence(
                                api,backend,source,player,tpl,req,raw,
                                stop,progress,
                                trajectory_cache=trajectory_cache,
                                finale=(req.shot_id==last_shot_id),
                                players=roster_players,
                                kill_distance_floor=kill_distance_floor,
                                shot=by_id.get(req.shot_id))
                        _cancel(stop)
                        # fix66: a sequence take over 20%
                        # duplicate frames is rejected and
                        # re-filmed conventionally (PlanError
                        # handling below); the conventional
                        # final fallback accepts with warning.
                        from .camera_diagnostics import (
                            TAKE_DUPLICATE_REJECT_RATIO)
                        info=validate_take(
                            take,raw,req,ffmpeg,ffprobe,progress,
                            duplicate_reject_ratio=(
                                TAKE_DUPLICATE_REJECT_RATIO
                                if sequence_info.get("mode")
                                =="sequence" else None))
                        info["sequence_camera"]=sequence_info
                        # fix64 FINAL fallback tier: conventional
                        # filming accepts duplicate/dark/freeze
                        # only, with warnings + verdict recorded,
                        # so production cannot die on a
                        # deterministic defect.  Flicker/glitch-
                        # remaining already raised in
                        # validate_take (sequence mode then
                        # retakes per-frame once below; per-frame
                        # failure truncates/skips/stops).
                        _accept_defect_warnings(
                            info,req.shot_id,progress,
                            final_fallback=True)
                        timings=dict(info.get("phase_timings") or {})
                        seq_timings=(sequence_info.get(
                            "phase_timings") or {})
                        timings.update(seq_timings)
                        info["phase_timings"]=timings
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
                # first plan shot with no recording material to
                # fill it (nothing to export; fix85).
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
                if opts["scope"]=="changed":
                    raise
                # fix84 (PC 2026-12-15 18:03): shot-004 failed
                # hard camera QA (velocity_change x2) and the
                # truncation below dropped it AND the finale,
                # leaving 16.2s against a 27.9s music section.
                # When recording footage exists for this shot,
                # do not truncate: fill THIS shot with the
                # recording picture at render time (the render
                # path already does that for an unfilmed shot;
                # no black placeholder), keep the planned
                # duration, and film the remaining shots.
                # Without recording material the old
                # truncate-and-export rule below still applies.
                # fix85 (PC 2026-12-15 18:24): shot-001 itself
                # failed hard camera QA (AI push_in) and the old
                # plan_index==0 raise killed the whole production
                # before any export, even though recording footage
                # could fill the opening shot exactly like
                # shot-004.  The recording fallback therefore
                # applies to the first shot too; only with no
                # recording material does a first-shot failure
                # still stop (nothing to export).
                _shot=by_id.get(req.shot_id) or {}
                if project.get("recording") \
                        or _shot.get("source_file"):
                    for failed in (raw,raw.with_suffix(".wav")):
                        try:failed.unlink()
                        except OSError:pass
                    _reason=str(exc) or exc.__class__.__name__
                    recording_fallback_shots.add(req.shot_id)
                    failures.append({
                        "shot_id":req.shot_id,
                        "key":"normal_recording_fallback",
                        "label":None,"style":req.style,
                        "suffix":suffix,"reason":_reason})
                    plan.setdefault(
                        "capture_recording_fallback",[]).append({
                        "shot_id":req.shot_id,
                        "reason":_reason})
                    progress(
                        f"{plan_index+1}ショット目（{req.shot_id}）の"
                        "3D撮影が使えなかったため、このショットは"
                        "録画映像で補い、尺はそのままに残りの"
                        f"ショットを撮影します（理由：{_reason}）")
                    continue
                if plan_index==0:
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
                    "variant_selector"]=variant_selector.diagnostics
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
            # fix63 phase timing log (担当範囲): where this
            # take's wall-clock went, in the log + diagnostics.
            _timings=info.get("phase_timings") or {}
            if _timings:
                progress(
                    f"{req.shot_id}{suffix}工程時間："
                    +"／".join(
                        f"{k.replace('_seconds','')}={v:.1f}s"
                        for k,v in _timings.items()
                        if isinstance(v,(int,float))))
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
    "shots": {shot_id: {"source": ...}}}.  fix63 take
    merging: a normally-filmed shot is NOT filmed again --
    its normal record is handed over as its replay-only take
    (same video/audio files, "shots" source
    "normal_take_shared"), so normal + replayonly takes
    cover every shot in 3D with fewer takes (4 shots:
    14 -> 10).  A failed dedicated replay-only take is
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
        # fix63: hand the normal record over as the
        # replay-only take of every shared shot that was
        # actually filmed (a truncated/failed normal take
        # leaves no record, so nothing is shared for it).
        replayonly_shots=session_info.get("replayonly_shots") or {}
        shared=0
        for sid,row in replayonly_shots.items():
            if (isinstance(row,dict)
                    and row.get("source")=="normal_take_shared"
                    and sid in normal
                    and sid not in replayonly_takes):
                replayonly_takes[sid]=dict(normal[sid])
                shared+=1
        dedicated=len(replayonly_takes)-shared
        progress("リプレイのみ版：専用"
                 f"{dedicated}テイク撮影＋通常テイク共有"
                 f"{shared}テイク（通常テイクと同じ1回の"
                 "スキャンで撮影）")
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
