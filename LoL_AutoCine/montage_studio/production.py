"""End-to-end local production + immutable, shot-granularity revision bundles.

No worker/Task dispatch, credentials, install, or remote AI. A live capture
is explicit; default is the recording path. Each output is create-only.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import copy
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid

from . import media
from .auto_judgment import (auto_judgment_summary, styles_for_plan,
                            weaken_degraded_styles)
from .direction import choose_direction, shot_style, validate_style, revision_range, with_effects
from .live_capture import (capture_multiangle_shots, capture_shots,
                           capture_shots_with_multiangle,
                           collect_event_export, validate_capture_options)
from .multiangle import (composite_take, contrast_source_ranges,
                         shot_kill_offsets, slice_windows)
from .planner import (ALL_KILL_SCENES_DROPPED_WARNING, FPS, PlanError,
                      Sync, duration_mismatch, number, truncate_plan)
from .dor_clips import safe_folder_path, validate_dor_filename
from .project import output_mode_of, prepare, revise_plan
from .capture_bridge import draft_handoff
from .production_render import (ASPECT_HORIZONTAL, ASPECT_VERTICAL,
                                RECORDING_CROP_ZOOM, RENDERER_VERSION,
                                assemble, cutaway_ranges,
                                render_checked, resolve_encoder, verify_segment)

SCHEMA="AC_MONTAGE_PRODUCTION_V1"
MAX_MANIFEST=16*1024*1024

_APP_FINGERPRINT=None


def _app_fingerprint():
    """Hash of the app source that decides plan/camera/color/render.

    fix55 (Aimin 2026-12-14): after `git pull` updated the app, a
    music-only change still reused the previous bundle's plan and
    segments, so the new camera/color/density never appeared --
    "最初から前回のつかったらあらしくならん".  Every finished
    bundle is stamped with this fingerprint (see _finish) and a
    music-only remake only reuses a bundle stamped with the
    CURRENT fingerprint.  Bundles from before this stamp (no
    fingerprint) never match, so the first production after an
    update is always fresh; music-only reuse works again from
    that fresh bundle onward.
    """
    global _APP_FINGERPRINT
    if _APP_FINGERPRINT is not None:
        return _APP_FINGERPRINT
    here = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for folder in (here, here.parent / "core"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            digest.update(path.parent.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.name.encode("utf-8"))
            digest.update(b"\0")
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"<unreadable>")
            digest.update(b"\0")
    _APP_FINGERPRINT = digest.hexdigest()
    return _APP_FINGERPRINT


class EncodeProgress:
    """Overall encode percentage for one render bundle.

    Segment encodes take 85% of the bar, weighted by segment length;
    inside a segment the FFmpeg encode is 80% and the readback QA is
    the remaining 20%, so a finished encode never claims the whole
    segment. Joining/mixing takes the next 10% and final QA the last
    stretch, capped at 99 until the caller publishes the result.
    Messages keep the existing string progress protocol
    (media.encode_progress_message) and never move backwards, even
    when a segment is retried with another encoder/style.
    """

    def __init__(self,progress,shots,tag=""):
        self.progress=progress
        self.tag=tag
        self.total_frames=max(1,sum(
            shot["output_end"]-shot["output_start"] for shot in shots))
        self.done_frames=0
        self._lock=threading.Lock()  # fix44: parallel segments
        self._last=-1
        self._last_label=None

    def emit(self,percent,label):
        message=media.encode_progress_message(percent,label)
        value=int(message.split("%",1)[0].rsplit(" ",1)[1])
        with self._lock:
            if value<self._last or (value==self._last and label==self._last_label):
                return
            self._last=value
            self._last_label=label
            self.progress(message)

    def segment_label(self,index,count):
        return f"{self.tag}エンコード中（区間 {index+1}/{count}）"

    def segment_start(self,index,count):
        self.emit(85*self.done_frames/self.total_frames,
                  self.segment_label(index,count))

    def segment_fraction(self,index,count,frames):
        base=self.done_frames
        label=self.segment_label(index,count)
        return lambda fraction: self.emit(
            85*(base+frames*0.8*max(0.,min(1.,fraction)))/self.total_frames,
            label)

    def segment_done(self,index,count,frames):
        with self._lock:
            self.done_frames+=frames
        self.emit(85*self.done_frames/self.total_frames,
                  self.segment_label(index,count))

    def assemble_fraction(self):
        return lambda fraction: self.emit(
            85+10*max(0.,min(1.,fraction)),
            f"{self.tag}連続BGMと実プレイ音を合成中")

    def assemble_message(self,message):
        # assemble() reports its two phases as plain strings; map them
        # onto the reserved tail of the bar instead of losing the %.
        if "品質検査" in message or "確認中" in message:
            self.emit(96,f"{self.tag}最終確認中")
        else:
            self.emit(85,f"{self.tag}連続BGMと実プレイ音を合成中")

    def bundle_done(self):
        self.emit(99,f"{self.tag}最終確認中")


def _capture_duplicate_ratio(capture):
    """Take duplicate-frame ratio from capture QA (fix49).

    Over 5% the segment render repairs freeze-jump takes with
    mpdecimate + blend interpolation; missing QA (old captures)
    means no repair, the previous behaviour."""
    qa=(capture or {}).get("qa") or {}
    dup=qa.get("duplicate_qa") or {}
    try:
        return float(dup.get("duplicate_ratio"))
    except (TypeError,ValueError):
        return None


def _capture_head_offset(capture):
    """Recorder head overhead of a filmed take, in seconds.

    validate_take records per-event sync deltas (observed minus
    planned event position inside the filmed MP4).  Their mean is
    how far the filmed footage lags the shot timeline; seeking it
    off keeps 3D -> gameplay -> 3D on one continuous match-time
    flow with no repeated slice.  Clamped to 0..1s; missing QA
    (old captures) means no seek, the previous behaviour.
    """
    deltas=(capture or {}).get("qa",{}).get("event_offset_seconds") or []
    values=[]
    for value in deltas:
        try:
            values.append(float(value))
        except (TypeError,ValueError):
            continue
    if not values:
        return 0.
    offset=max(0.,min(1.,sum(values)/len(values)))
    # Never seek past the spare frames: the filmed take must still
    # cover the whole shot after the head seek, otherwise the
    # segment renders short and verification fails.
    qa=(capture or {}).get("qa",{})
    try:
        spare=(float(qa["frames"])-float(qa["expected_frames"]))/60.
    except (KeyError,TypeError,ValueError):
        spare=None
    if spare is not None:
        offset=min(offset,max(0.,spare))
    return offset


# fix64: the multiangle (normal) version is a contrast
# structure -- recording opening/transition, 3D climax -- not
# the fix59 all-3D base.  The old marker value is still
# accepted so bundles made before fix64 revise/remake through
# the same branch (their segments are not reused: the planned
# source_ranges differ, see _render_bundle).
MULTIANGLE_CONTRAST_BASE="recording_contrast_3d_climax"
MULTIANGLE_ALL_3D_BASE="3d_takes_recording_audio"


def _multiangle_base(capture):
    """True when a capture record is a multiangle composite.
    The marker lives in the capture QA, so it is part of the
    segment cache key and survives revise/remake."""
    qa=(capture or {}).get("qa") or {}
    return (qa.get("multiangle") or {}).get("base") in (
        MULTIANGLE_CONTRAST_BASE,MULTIANGLE_ALL_3D_BASE)


def _recording_source(project,shot):
    """(source, available, reason) for a shot's recording.

    The recording picture for the contrast structure comes from
    the shot's own clip (dor) or the project recording, at its
    original framing size.  Unavailable -- replay-only input,
    no recording material, a missing file, or no source_start
    to sync from -- means the multiangle shot falls back to
    all-3D and the reason is recorded in the diagnostics."""
    source=shot.get("source_file") or project.get("recording")
    if project.get("input_mode")=="replay_only":
        return source,False,"replay_only_input_no_recording"
    if not source:
        return source,False,"no_recording_material"
    if type(shot.get("source_start")) is not int:
        return source,False,"recording_sync_missing"
    try:
        path=Path(source).expanduser()
        usable=path.is_file() and not path.is_symlink()
    except (TypeError,ValueError,OSError):
        usable=False
    if not usable:
        return source,False,"recording_file_missing"
    return source,True,""


def _enrich_source_ranges(shot,rows):
    """Add output/match frame coordinates to source ranges.

    Match frames are source_start + shot-local frame (the
    recording timeline the 3D take is synced to), so the
    diagnostics prove the ranges advance through match time
    without repeating an instant across a source switch."""
    base=(shot["source_start"]
          if type(shot.get("source_start")) is int
          else shot["output_start"])
    out=[]
    for row in rows:
        out.append({**row,
            "output_start_frame":
                shot["output_start"]+row["start_frame"],
            "output_end_frame":
                shot["output_start"]+row["end_frame"],
            "match_start_frame":base+row["start_frame"],
            "match_end_frame":base+row["end_frame"]})
    return out


def _whole_source_range(shot,source,role):
    n=shot["output_end"]-shot["output_start"]
    return _enrich_source_ranges(shot,[{
        "source":source,"role":role,"start_frame":0,
        "end_frame":n,"start_seconds":0.0,
        "end_seconds":round(n/FPS,6)}])


def _planned_source_ranges(shot,*,kind,is_first,is_finale,
                           recording_available):
    """Per-shot source partition for the diagnostics.

    kind: "multiangle" (fix64 contrast, or all-3D fallback
    when no recording), "replayonly" (all 3D), "mixed" (the
    old accent cutaway: recording main, 3D outer ranges) or
    "recording" (no filmed take)."""
    if kind=="multiangle":
        return _enrich_source_ranges(
            shot,contrast_source_ranges(
                shot,is_first=is_first,is_finale=is_finale,
                recording_available=recording_available))
    if kind=="replayonly":
        return _whole_source_range(shot,"3d","replayonly_all_3d")
    if kind=="mixed":
        n=shot["output_end"]-shot["output_start"]
        rows=[];cursor=0
        for a,b in cutaway_ranges(shot):
            if a>cursor:
                rows.append({"source":"recording",
                             "role":"recording_main",
                             "start_frame":cursor,"end_frame":a,
                             "start_seconds":round(cursor/FPS,6),
                             "end_seconds":round(a/FPS,6)})
            rows.append({"source":"3d","role":"accent_cutaway",
                         "start_frame":a,"end_frame":b,
                         "start_seconds":round(a/FPS,6),
                         "end_seconds":round(b/FPS,6)})
            cursor=b
        if cursor<n:
            rows.append({"source":"recording",
                         "role":"recording_main",
                         "start_frame":cursor,"end_frame":n,
                         "start_seconds":round(cursor/FPS,6),
                         "end_seconds":round(n/FPS,6)})
        return _enrich_source_ranges(shot,rows)
    return _whole_source_range(
        shot,"recording","recording_only")


def _aa_intervals_for_shot(shot):
    """Shot-local output-second AA intervals, or None.

    fix64 wiring planner -> presentation: planner records
    aa_windows on the match clock with output frames
    (output_start_frame/output_end_frame); presentation's
    impact envelope wants shot-local output seconds
    (shot["aa_intervals"], honoured by build_presentation).
    Only detected AA rushes become intervals -- the planner
    fallback window (kill-1.2..kill, detected=False) is a
    camera-emphasis guess, and turning it into an impact hill
    would boost every approach with no AA evidence.  Returns
    None when the shot carries no planner AA data at all (old
    plan: leave any existing aa_intervals untouched)."""
    windows=shot.get("aa_windows")
    if not isinstance(windows,(list,tuple)) or not windows:
        window=shot.get("aa_window")
        windows=[window] if isinstance(window,dict) and window \
            else None
    if windows is None:
        return None
    start=shot["output_start"]
    duration=(shot["output_end"]-start)/FPS
    intervals=[]
    for window in windows:
        if not isinstance(window,dict) \
                or not window.get("detected"):
            continue
        a=window.get("output_start_frame")
        b=window.get("output_end_frame")
        if type(a) is int and type(b) is int:
            lo,hi=(a-start)/FPS,(b-start)/FPS
        else:
            # Match-clock-only record: anchor its end on the
            # matching kill event's output frame.
            try:
                span=float(window["end_s"]) \
                    -float(window["start_s"])
            except (KeyError,TypeError,ValueError):
                continue
            hi=None
            for event in shot.get("events") or ():
                if isinstance(event,dict) \
                        and event.get("role")=="kill" \
                        and type(event.get("output_frame")) is int \
                        and (window.get("event_id") is None
                             or event.get("id")
                             ==window.get("event_id")):
                    hi=(event["output_frame"]-start)/FPS
                    break
            if hi is None or span<=0:
                continue
            lo=hi-span
        lo=max(0.0,lo);hi=min(duration,hi)
        if hi>lo:
            intervals.append([round(lo,4),round(hi,4)])
    intervals.sort()
    return intervals


def _annotate_aa_intervals(plan):
    """Stamp shot["aa_intervals"] before styles are judged.

    build_presentation is called inside auto_judgment (not a
    production file), so the conversion happens here, on the
    plan shots styles_for_plan will read.  Idempotent."""
    if not isinstance(plan,dict):
        return plan
    for shot in plan.get("shots") or ():
        if isinstance(shot,dict):
            intervals=_aa_intervals_for_shot(shot)
            if intervals is not None:
                shot["aa_intervals"]=intervals
    return plan


def _hitstop_local(shot):
    """Hitstop candidates in shot-local seconds (record only).

    fix64: planner hitstop_candidates (micro stops at AA hits
    + the kill) are recorded in the segment diagnostics, but
    NOT rendered as extra speed breakpoints: the existing
    landing speed ramp already carries a kill hit-stop
    plateau, and adding 1.5-4-frame warp pieces per AA hit
    would multiply minterpolate pieces and risk judder /
    frame-count drift for a sub-perceptual stop.  Revisit
    only with a measured warp that tolerates micro pieces."""
    out=[]
    start=shot["output_start"]
    for cand in shot.get("hitstop_candidates") or ():
        if not isinstance(cand,dict):
            continue
        frame=cand.get("output_frame")
        out.append({
            "kind":cand.get("kind"),
            "local_seconds":(round((frame-start)/FPS,4)
                             if type(frame) is int else None),
            "duration_s":cand.get("duration_s"),
            "strength":cand.get("strength"),
            "beat_diff_ms":cand.get("beat_diff_ms"),
            "rendered":False})
    return out


def _scaled_progress(progress,base,span):
    """Map one bundle's 0..99% messages into a slice of the whole job.

    Used when both orientations render: horizontal fills the first
    half of the bar and vertical the second, instead of restarting
    at 0%. Plain (non-percentage) messages pass through unchanged.
    """
    def scaled(message):
        if isinstance(message,str) and message.startswith("制作進捗 "):
            head,sep,label=message.partition("｜")
            try:
                percent=float(head.removeprefix("制作進捗 ").removesuffix("%"))
            except ValueError:
                progress(message)
                return
            progress(media.encode_progress_message(
                base+span*percent/100,label if sep else "エンコード中"))
        else:
            progress(message)
    return scaled


def _sha(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda:f.read(1024*1024),b""):h.update(block)
    return h.hexdigest()


def _file_info(path):
    p=media.local_file(path)
    before=p.stat()
    digest=_sha(p)
    after=p.stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
        raise PlanError("素材の読み取り中に変更を検出")
    return {"bytes":after.st_size,"sha256":digest}


def _fingerprints(project,require_events=None):
    result={}
    for name in ("recording","music","events_json","replay","reference"):
        p=project.get(name)
        if not p:continue
        if name=="reference" and isinstance(p,str) and p.startswith(("https://","http://")):
            # Registered only. Never fetch the URL.
            continue
        path=media.local_file(p)
        result[name]={"path":str(path),**_file_info(path)}
    # require_events=None means "decide from the mode": a recording-only
    # production has no scanner events (the manual-events file is the
    # only event source, and it is deliberately not fingerprinted --
    # see _snapshot), so events_json is not required. Other modes keep
    # the old default (required). Explicit True/False still wins.
    # Replay-only has no recording: the required set is music + replay
    # (+ events_json when require_events). The pre-scan call passes
    # require_events=False (events_json is about to be created by
    # collect_event_export), so only music + replay are required there.
    if require_events is None:
        if project.get("input_mode")=="replay_only":
            require_events=True
        else:
            require_events=project.get("input_mode")!="recording_only"
    spec=project.get("dor_clips")
    if spec is not None and not isinstance(spec,dict):
        raise PlanError("dor.ggクリップ情報が不正です")
    if isinstance(spec,dict):
        clips=spec.get("clips") or []
        if not isinstance(clips,list) or any(
                not isinstance(c,dict) for c in clips):
            raise PlanError("dor.ggクリップ情報が不正です")
        for clip in clips:
            validate_dor_filename(clip.get("filename"))
            if spec.get("folder") and clip.get("path"):
                # fix26-12: a saved spec must not point outside the
                # dor folder it claims to come from.
                expected=safe_folder_path(spec["folder"],clip["filename"])
                if Path(clip["path"]).expanduser().resolve()!=expected:
                    raise PlanError(
                        "dor.ggクリップがフォルダの外を指しています"
                        f"（{clip['filename']}）。"
                        "フォルダを読み込み直してください")
            if clip.get("file_exists") and clip.get("path"):
                path=media.local_file(clip["path"])
                result[f"dor_clip:{clip.get('filename')}"]={
                    "path":str(path),**_file_info(path)}
    if project.get("input_mode")=="replay_only":
        required={"music","replay"}|({"events_json"} if require_events else set())
    else:
        required={"recording","music"}|({"events_json"} if require_events else set())
    if not required<=set(result):raise PlanError("素材不足")
    return result


def _canonical(v):
    return json.dumps(v,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":"))


def _same(a,b):return _canonical(a)==_canonical(b)


def _json_write(path,value):
    with Path(path).open("x",encoding="utf-8") as f:
        f.write(json.dumps(value,ensure_ascii=False,allow_nan=False,indent=2))
        f.write("\n")


def _json_read(path):
    p=media.local_file(path,{".json"})
    if p.stat().st_size>MAX_MANIFEST:raise PlanError("制作履歴が大きすぎます")
    return json.loads(p.read_text(encoding="utf-8"))


def _stop(stop):
    if stop is not None and stop.is_set():raise PlanError("CANCELLED_NO_RETRY")


def estimate_production_bytes(duration_frames,aspects=1,capture=False):
    """Rough bytes a production needs on the output filesystem.

    Segments (CRF17/NVENC CQ18 video + PCM audio) plus the joined
    candidate MP4, per rendered aspect, plus filmed takes when
    capturing, plus a fixed margin for manifests/retries. This is
    deliberately an over-estimate: stopping before filming with a
    clear message beats dying mid-encode on a full disk.
    """
    if type(duration_frames) is not int or duration_frames<=0:
        raise PlanError("制作の長さが不正です")
    # "aspects" counts rendered bundles: horizontal/vertical
    # plus the multi-angle and replay-only versions (fix37).
    if type(aspects) is not int or not 1<=aspects<=6:
        raise PlanError("出力の縦横数が不正です")
    seconds=duration_frames/FPS
    per_aspect=seconds*(3.5+1.2)*1024*1024
    takes=seconds*2.0*1024*1024*aspects if capture else 0
    return int(64*1024*1024+per_aspect*aspects+takes)


def ensure_disk_space(directory,required_bytes):
    """Stop in Japanese before production when the disk is short
    (fix26-10). Returns the free bytes."""
    if type(required_bytes) is not int or required_bytes<=0:
        raise PlanError("必要な空き容量の見積もりが不正です")
    target=Path(directory)
    if not target.is_dir():
        target=target.parent
    try:
        free=shutil.disk_usage(target).free
    except OSError as exc:
        raise PlanError(f"空き容量を確認できませんでした：{target}") from exc
    if free<required_bytes:
        raise PlanError(
            "ディスクの空き容量が足りないため制作を開始しません"
            f"（必要 約{required_bytes/1024/1024:.0f}MB／"
            f"空き 約{free/1024/1024:.0f}MB／保存先 {target}）。"
            "空き容量を増やすか、別の保存先を選んでください")
    return free


def _process_start_marker(pid):
    """OS process-start identity for ``pid``, or None.

    Linux: /proc/<pid>/stat starttime (+ boot id). Windows:
    GetProcessTimes creation time. Used to tell a live holder from
    a reused PID; when unavailable the wall-clock start recorded
    in the lock is the fallback evidence.
    """
    if os.name=="nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32=ctypes.windll.kernel32
            handle=kernel32.OpenProcess(0x1000,False,pid)
            if not handle:
                return None
            try:
                creation=wintypes.FILETIME()
                exit_t=wintypes.FILETIME()
                kernel_t=wintypes.FILETIME()
                user_t=wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                        handle,ctypes.byref(creation),ctypes.byref(exit_t),
                        ctypes.byref(kernel_t),ctypes.byref(user_t)):
                    return None
                value=(creation.dwHighDateTime<<32)|creation.dwLowDateTime
                return f"win:{value}"
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        stat=Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # comm may contain spaces/parens: fields after the last ") "
        # start at field 3 (state); starttime is field 22.
        starttime=stat.rsplit(") ",1)[1].split()[19]
    except (OSError,IndexError,ValueError):
        return None
    try:
        boot=Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="ascii").strip()
    except OSError:
        boot=""
    return f"proc:{boot}:{starttime}"


def _pid_alive(pid):
    if type(pid) is not int or pid<=0:
        return False
    if pid==os.getpid():
        return True
    if os.name=="nt":
        try:
            import ctypes
            kernel32=ctypes.windll.kernel32
            handle=kernel32.OpenProcess(0x1000,False,pid)
            if not handle:
                return False
            try:
                code=ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle,ctypes.byref(code)):
                    return True  # cannot tell: assume alive, never steal
                return code.value==259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid,0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _lock_holder_state(p):
    """("dead"|"alive"|"foreign", detail) for an existing lock file.

    "dead": a parseable lock whose holder process is gone (or whose
    PID was reused by a process with a different start marker) --
    safe to take over. "alive": holder still running. "foreign":
    unparseable/legacy marker -- never deleted automatically.
    """
    if p.is_symlink():
        return "foreign","シンボリックリンクです"
    try:
        raw=p.read_text(encoding="utf-8")
    except OSError:
        return "foreign","読み取れません"
    try:
        data=json.loads(raw)
    except ValueError:
        return "foreign","形式が不明です"
    if not isinstance(data,dict) or type(data.get("pid")) is not int \
            or data["pid"]<=0 or not isinstance(data.get("token"),str) \
            or not data["token"]:
        return "foreign","形式が不明です"
    pid=data["pid"]
    if not _pid_alive(pid):
        return "dead",f"PID {pid} は終了しています"
    recorded=data.get("process_start")
    current=_process_start_marker(pid)
    if recorded and current and recorded!=current \
            and recorded.split(":",1)[0]==current.split(":",1)[0]:
        return "dead",f"PID {pid} は別のプロセスに再利用されています"
    return "alive",f"PID {pid} が制作中です"


@contextmanager
def production_lock():
    # Separate from AutoCine's protected Task locks. Same local user's Studio
    # processes share this marker. The lock records PID + start time
    # (process-start marker when the OS provides one, wall clock
    # otherwise). A lock whose holder is dead is taken over
    # (fix26-9: a crashed production must not block forever); a live
    # holder or a foreign/legacy marker stops production and the
    # message names the lock path to delete by hand.
    p=Path(tempfile.gettempdir())/"AutoCine-Montage-Studio-production.lock"
    token=uuid.uuid4().hex
    payload=json.dumps({
        "schema":"AC_MONTAGE_PRODUCTION_LOCK_V1",
        "pid":os.getpid(),
        "process_start":_process_start_marker(os.getpid()),
        "started_at_wall":time.time(),
        "token":token},ensure_ascii=False)
    for _attempt in range(4):
        try:
            with p.open("x",encoding="utf-8") as f:f.write(payload)
            break
        except FileExistsError:
            state,detail=_lock_holder_state(p)
            if state!="dead":
                raise PlanError(
                    "他のStudio制作中、または未確認の停止マーカーが"
                    f"あります（{detail}）。ロックファイル：{p}。"
                    "制作中でないことが確実なら、このファイルを"
                    "削除してから再実行してください")
            # Take over only if the file is still exactly the dead
            # holder's lock we just inspected (no race stealing).
            try:
                before=p.read_text(encoding="utf-8")
                state2,_=_lock_holder_state(p)
                if state2!="dead" or p.read_text(encoding="utf-8")!=before:
                    continue
                p.unlink()
            except OSError:
                continue
    else:
        raise PlanError(
            f"制作ロックを取得できませんでした。ロックファイル：{p}。"
            "制作中でないことが確実なら、このファイルを削除して"
            "から再実行してください")
    try:yield
    finally:
        try:
            if not p.is_symlink() and p.is_file():
                data=json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data,dict) and data.get("token")==token:
                    p.unlink()
        except (OSError,ValueError):
            pass


def _output_paths(output):
    if output is None or (isinstance(output,str) and not output.strip()):
        raise PlanError("出力先のMP4が指定されていません")
    if not isinstance(output,(str,os.PathLike)) or str(output).startswith(("//","\\\\")) or "://" in str(output):
        raise PlanError("ローカルの新規MP4を指定してください")
    p=Path(output).expanduser()
    if p.suffix.lower()!=".mp4" or p.exists() or p.is_symlink() or not p.parent.is_dir():
        raise PlanError("新規MP4を指定してください（上書き禁止）")
    out=p.parent.resolve(strict=True)/p.name
    root=out.with_name(out.stem+".autocine")
    if root.exists() or root.is_symlink():raise PlanError("同名の制作履歴が存在します（上書き禁止）")
    return out,root


def _aspects_for_mode(mode):
    """Render aspects for an output_mode, in order (horizontal first).
    "horizontal" -> ["16:9"], "vertical" -> ["9:16"],
    "both" -> ["16:9", "9:16"]. `mode` is already validated by
    output_mode_of; an unknown value fails loudly."""
    if mode=="horizontal":
        return [ASPECT_HORIZONTAL]
    if mode=="vertical":
        return [ASPECT_VERTICAL]
    if mode=="both":
        return [ASPECT_HORIZONTAL,ASPECT_VERTICAL]
    raise PlanError("出力モードが不正です（horizontal / vertical / both）")


def _shorts_paths(out):
    """(output, root) for the vertical file of a "both" production.

    The vertical file is the horizontal file's name with "_shorts"
    appended (design section 4.2): montage.mp4 -> montage_shorts.mp4,
    with its own <stem>_shorts.autocine root. Validated the same
    create-only way as the primary output, so a name clash fails
    fast before any rendering starts.
    """
    shorts=out.with_name(out.stem+"_shorts.mp4")
    return _output_paths(str(shorts))


def _multiangle_paths(out):
    """(output, root) for the multi-angle file: <stem>_multiangle.mp4
    with its own <stem>_multiangle.autocine root, validated the
    same create-only way as the primary/shorts outputs."""
    multi=out.with_name(out.stem+"_multiangle.mp4")
    return _output_paths(str(multi))


def _multiangle_composites(root,multi_root,plan,captures,extra,ffmpeg,progress,
                           recording_available=None):
    """Composite takes for the multi-angle bundle, or (None, diag).

    For every normally-filmed shot with at least one extra angle,
    the normal take + extra takes are spliced by slice_windows
    (kill windows on the normal take) into multi_root as
    <shot>-capture.mp4, reusing the normal take's WAV.  Shots
    whose extra angles all failed (or whose composite failed)
    fall back to a verified copy of the normal take, so the
    multi-angle bundle always covers the same shots as the
    normal one.  When no shot has a usable extra angle, no
    multi-angle version is made at all and the root is removed.
    The diagnostics dict is recorded in plan["multiangle"].

    fix64: ``recording_available`` (bool, or {shot_id: bool};
    None assumes available) decides the contrast structure per
    shot -- recording opening/transition with the 3D composite
    at the climax, or the all-3D fallback without recording
    material.  Extra angles rotate only inside the visible 3D
    climax ranges (slice_windows visible_ranges), and each
    shot's source ranges are recorded in the diagnostics."""
    failures=list(extra.get("failures") or [])
    diag={"enabled":True,"status":"pending","shots":{},
          "failures":failures,
          "structure":"recording_opening_transition_3d_climax"}
    def _available(sid):
        if isinstance(recording_available,dict):
            return bool(recording_available.get(sid))
        return True if recording_available is None \
            else bool(recording_available)
    planned={}
    for index,shot in enumerate(plan["shots"]):
        sid=shot["shot_id"]
        record=captures.get(sid)
        is_finale=(bool(shot.get("finale_tail"))
                   or shot is plan["shots"][-1])
        if record is None:
            diag["shots"][sid]={
                "filmed":False,
                "reason":"通常撮影していないショットです",
                "recording_available":_available(sid),
                "source_ranges":_whole_source_range(
                    shot,"recording",
                    "recording_fallback_unfilmed")}
            continue
        source_ranges=_planned_source_ranges(
            shot,kind="multiangle",is_first=index==0,
            is_finale=is_finale,
            recording_available=_available(sid))
        takes=sorted((extra.get("takes") or {}).get(sid) or [],
                     key=lambda t:t.get("angle_index",0))
        meta=(extra.get("shots") or {}).get(sid) or {}
        duration=(shot["output_end"]-shot["output_start"])/FPS
        windows=slice_windows(
            duration,shot_kill_offsets(shot),1+len(takes),
            finale=is_finale,  # fix38 one-take linger
            visible_ranges=(
                [(r["start_seconds"],r["end_seconds"])
                 for r in source_ranges if r["source"]=="3d"]
                if _available(sid) else None))
        labels=[{"angle":0,"key":"normal","label":"通常",
                 "style":(record.get("qa") or {}).get("camera_style")}]
        labels+=[{"angle":i+1,"key":t.get("key"),"label":t.get("label"),
                  "style":t.get("style")} for i,t in enumerate(takes)]
        diag["shots"][sid]={
            "filmed":True,
            "normal_style":meta.get("normal_style")
                or (record.get("qa") or {}).get("camera_style"),
            "angles_planned":meta.get("angles") or [],
            "angles_filmed":[{"key":t.get("key"),"label":t.get("label"),
                              "style":t.get("style"),
                              "params":t.get("params") or {},
                              "video":t.get("video")} for t in takes],
            "windows":[{**w,"label":labels[w["angle"]]["label"],
                        "style":labels[w["angle"]]["style"]}
                       for w in windows],
            "recording_available":_available(sid),
            "source_ranges":source_ranges,
            "failures":[f for f in failures if f.get("shot_id")==sid],
        }
        planned[sid]=(record,takes,windows,duration)
    if not any(takes for _,takes,_,_ in planned.values()):
        diag["status"]="no_extra_angles"
        progress("複数視点：追加視点が撮影できなかったため、"
                 "複数視点版は作りません")
        return None,diag
    multi_root.mkdir()
    # fix63 speed: composites are independent per shot (own
    # output file, own takes) and each is one NVENC encode,
    # so run them in parallel up to the same 3-session cap
    # as segment renders (_segment_workers) instead of one
    # shot at a time.  Results are collected in plan order,
    # so diag/failures stay deterministic.
    def composite_one(item):
        sid,(record,takes,windows,duration)=item
        _copy_verified(root/record["audio"],multi_root/record["audio"],
                       record["audio_info"])
        qa=copy.deepcopy(record["qa"])
        done=False;failure=None;video_info=None
        if takes:
            try:
                result=composite_take(
                    ffmpeg,
                    [root/record["video"]]
                    +[root/t["video"] for t in takes],
                    windows,multi_root/record["video"],
                    offsets=[_capture_head_offset(record)]
                    +[_capture_head_offset(t) for t in takes])
                qa.update({
                    "frames":result["frames"],
                    "event_offset_seconds":[0.0]*len(
                        qa.get("event_offset_seconds") or []),
                    "event_sync_correction_seconds":0.0,
                    "event_sync_corrected":False,
                    "take_duration_seconds":round(duration,6),
                    "duration_overhead_seconds":0.0,
                    "multiangle":{
                        "status":"composited",
                        "base":(MULTIANGLE_CONTRAST_BASE
                                if diag["shots"][sid]
                                ["recording_available"]
                                else MULTIANGLE_ALL_3D_BASE),
                        "source_ranges":
                            diag["shots"][sid]["source_ranges"],
                        "angles":[t.get("label") for t in takes],
                        "windows":diag["shots"][sid]["windows"],
                        "composite_seconds":
                            result.get("composite_seconds"),
                        "composite_encoder":result.get("encoder")},
                })
                done=True
            except Exception as exc:
                failure={"shot_id":sid,"key":None,
                         "label":"合成","style":None,
                         "suffix":"",
                         "reason":str(exc) or exc.__class__.__name__}
                progress(f"複数視点：{sid}の合成に失敗したため通常テイク"
                         f"のままにします（理由：{exc}）")
        if not done:
            _copy_verified(root/record["video"],
                           multi_root/record["video"],
                           record["video_info"])
            video_info=record["video_info"]
            qa["multiangle"]={
                "status":"normal_take_fallback",
                "base":(MULTIANGLE_CONTRAST_BASE
                        if diag["shots"][sid]
                        ["recording_available"]
                        else MULTIANGLE_ALL_3D_BASE),
                "angles":[],
                "source_ranges":
                    diag["shots"][sid]["source_ranges"],
                "windows":diag["shots"][sid]["windows"]}
        return sid,{"video":record["video"],
                    "audio":record["audio"],"qa":qa,
                    "video_info":video_info,
                    "audio_info":record["audio_info"]},done,failure
    workers=min(3,len(planned))
    if workers>1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes=list(pool.map(composite_one,planned.items()))
    else:
        outcomes=[composite_one(item) for item in planned.items()]
    raw={};composited=0
    for sid,record_out,done,failure in outcomes:
        raw[sid]=record_out
        diag["shots"][sid]["composite"]=(
            "composited" if done else "normal_take_fallback")
        composited+=bool(done)
        if failure is not None:
            failures.append(failure)
            diag["shots"][sid]["failures"].append(failure)
    if not composited:
        diag["status"]="composite_failed"
        shutil.rmtree(multi_root,ignore_errors=True)
        progress("複数視点：合成できたショットがないため、"
                 "複数視点版は作りません")
        return None,diag
    diag["status"]="ready"
    contrast=[sid for sid,row in diag["shots"].items()
              if row.get("filmed")
              and row.get("recording_available")]
    diag["base"]=(MULTIANGLE_CONTRAST_BASE if contrast
                  else MULTIANGLE_ALL_3D_BASE)
    diag["recording_contrast_shots"]=contrast
    diag["all_3d_fallback_shots"]=[
        sid for sid,row in diag["shots"].items()
        if row.get("filmed")
        and not row.get("recording_available")]
    diag["composited_shots"]=composited
    return _capture_record(multi_root,raw),diag


def _replayonly_paths(out):
    """(output, root) for the replay-only file:
    <stem>_replayonly.mp4 with its own
    <stem>_replayonly.autocine root, validated the same
    create-only way as the primary/multi-angle outputs."""
    replay=out.with_name(out.stem+"_replayonly.mp4")
    return _output_paths(str(replay))


def _replayonly_styles(styles):
    """Styles for the replay-only bundle: unified grade + glow.

    Camera work and colour carry a replay-only montage
    (Aimin 2026-12-12; lolnam/じゃねっとさん research): one
    warm unified grade on every shot, highlight glow and a
    bright haze (the filming session already applies the
    game-engine DOF/fog to every take).  Existing おまかせ
    presentation values are kept, only floored so the look
    never drops out on a quiet shot or a manual preset."""
    from .presentation import UNIFIED_GRADE
    out=copy.deepcopy(styles)
    for style in out.values():
        if not isinstance(style,dict):
            continue
        pres=style.get("presentation")
        if not isinstance(pres,dict):
            pres={};style["presentation"]=pres
        pres["grade"]={"name":UNIFIED_GRADE["name"],
                       "hue":UNIFIED_GRADE["hue"],
                       "saturation":UNIFIED_GRADE["saturation"],
                       "contrast":UNIFIED_GRADE["contrast"],
                       "balance":list(UNIFIED_GRADE["balance"])}
        glow=pres.get("glow")
        if not isinstance(glow,dict):
            pres["glow"]={"base":0.05,"kill_boost":0.05,
                          "decay_seconds":1.2,"haze":0.15}
        else:
            glow["base"]=max(float(glow.get("base") or 0),0.05)
            # fix53b: haze is the neutral corner lift; forcing
            # it to 0 (fix46) is why replay-only corners measured
            # 0.69 vs centre in 2113.  Floor it like the normal
            # version instead of cutting it.
            glow["haze"]=max(float(glow.get("haze") or 0),0.15)
    return out


def _replayonly_plan(plan,diag):
    """fix86: replayonly purity -- unfilmed shots are EXCLUDED.

    Aimin 2026-12-15: the replay-only version contained actual
    play (recording) footage for shot-004, whose 3D filming
    failed camera QA (centre_offset) and was recording-filled
    by fix84.  That fill is right for multiangle but breaks
    replayonly's definition (all 3D, no recording).  No black
    placeholder either: the shot is dropped from this version
    only, remaining shots are re-timed contiguously (music
    truncates to the shorter cut, the standing rule when
    clips run out), and the exclusion is recorded.
    """
    excluded=list((diag or {}).get("excluded_shots") or [])
    if not excluded:
        return plan
    out=copy.deepcopy(plan)
    # Removed output ranges, for shifting anchors/beats with
    # the shots (media._validate_plan requires anchor_output
    # to stay a beat frame and output to stay contiguous).
    removed=[(int(sh["output_start"]),int(sh["output_end"]))
             for sh in out["shots"]
             if sh["shot_id"] in excluded]
    def shift(frame):
        return frame-sum(b-a for a,b in removed if b<=frame)
    shots=[];cursor=0
    for shot in out["shots"]:
        if shot["shot_id"] in excluded:
            continue
        length=int(shot["output_end"])-int(shot["output_start"])
        if isinstance(shot.get("anchor_output"),int):
            shot["anchor_output"]=shift(shot["anchor_output"])
        shot["output_start"]=cursor
        shot["output_end"]=cursor+length
        cursor+=length
        shots.append(shot)
    out["shots"]=shots
    out["duration_frames"]=cursor
    for key in ("beat_frames","downbeat_frames"):
        frames=out.get(key)
        if isinstance(frames,list):
            out[key]=sorted({shift(f) for f in frames
                             if isinstance(f,int)
                             and not any(a<=f<b for a,b in removed)
                             and shift(f)<cursor})
    out["replayonly_excluded_shots"]=excluded
    return out


def _replayonly_captures(root,replay_root,plan,captures,extra,progress):
    """Capture records for the replay-only bundle, or (None, diag).

    Aimin 2026-12-12: a montage made from the in-game replay
    alone -- no recording footage.  Every shot uses a 3D take,
    copied (verified) into the replay-only root under the
    standard <shot>-capture.mp4 name.

    fix63 (take merging, 14 -> 10 takes for 4 shots): the
    normal take is the shared take for both versions.  The
    filming side no longer needs a dedicated "-replayonly"
    take for a shot that already has a normal take -- this
    receiver accepts all three shapes without caring which
    the filming side produced:
      * no dedicated take (shared normal take only),
      * a dedicated take that IS the normal take (same
        video/audio files, source "normal_take_shared"),
      * a real dedicated take (unfilmed shots, or the old
        fix38 session), which still wins for that shot.
    fix86: a shot that could not be filmed is EXCLUDED from
    this version (never recording-filled, never a black
    placeholder); _replayonly_plan re-times the rest.  When
    no shot has a 3D take at all, no replay-only version is
    made.  The
    diagnostics dict is recorded in plan["replayonly"]."""
    failures=list((extra or {}).get("failures") or [])
    takes=(extra or {}).get("takes") or {}
    diag={"enabled":True,"status":"pending","shots":{},
          "failures":failures,
          "camera":"通常テイクを複数視点版と共有（fix63）。"
                   "通常撮影していないショットだけ専用テイク",
          "look":"統一グレード＋グロー＋明るい霧（撮影時DOF/霧）"}
    planned={}
    for shot in plan["shots"]:
        sid=shot["shot_id"]
        record=captures.get(sid)
        take=takes.get(sid)
        shared=(take is not None and record is not None
                and take.get("video")==record.get("video")
                and take.get("audio")==record.get("audio"))
        if take is not None and not shared:
            diag["shots"][sid]={"filmed":True,
                                "source":"replayonly_take",
                                "style":(take.get("qa") or {})
                                    .get("camera_style")}
            planned[sid]=(take["video"],take["audio"],
                          take.get("video_info")
                              or _file_info(root/take["video"]),
                          take.get("audio_info")
                              or _file_info(root/take["audio"]),
                          take["qa"])
        elif record is not None:
            diag["shots"][sid]={
                "filmed":True,
                "source":("normal_take_shared" if shared
                          else "normal_take"),
                "style":(record.get("qa") or {})
                    .get("camera_style")}
            planned[sid]=(record["video"],record["audio"],
                          record["video_info"],record["audio_info"],
                          record["qa"])
        else:
            reason=None
            for failure in failures:
                if failure.get("shot_id")==sid:
                    reason=failure.get("reason")
            diag["shots"][sid]={
                "filmed":False,"source":"excluded_unfilmed",
                "reason":reason or "3D撮影できませんでした"}
    if not planned:
        diag["status"]="no_filmed_shots"
        progress("リプレイのみ版：3D撮影できたショットがないため、"
                 "リプレイのみ版は作りません")
        return None,diag
    replay_root.mkdir()
    raw={}
    for sid,(video,audio,video_info,audio_info,qa) in planned.items():
        _copy_verified(root/video,replay_root/(sid+"-capture.mp4"),
                       video_info)
        _copy_verified(root/audio,replay_root/(sid+"-capture.wav"),
                       audio_info)
        qa=copy.deepcopy(qa)
        qa["replayonly"]={"source":diag["shots"][sid]["source"]}
        raw[sid]={"video":sid+"-capture.mp4",
                  "audio":sid+"-capture.wav","qa":qa,
                  "video_info":video_info,"audio_info":audio_info}
    fallback=[sid for sid,row in diag["shots"].items()
              if not row["filmed"]]
    diag["filmed_shots"]=len(planned)
    diag["shared_normal_take_shots"]=[
        sid for sid,row in diag["shots"].items()
        if row.get("source") in ("normal_take",
                                 "normal_take_shared")]
    diag["dedicated_take_shots"]=[
        sid for sid,row in diag["shots"].items()
        if row.get("source")=="replayonly_take"]
    # fix86: recording never enters replayonly; the legacy key
    # stays empty so old readers see purity, exclusions are
    # the recorded fact.
    diag["recording_fallback_shots"]=[]
    diag["excluded_shots"]=fallback
    diag["status"]=("ready_with_excluded_shots" if fallback
                    else "ready")
    if fallback:
        progress("リプレイのみ版："
                 f"{len(fallback)}ショットは3D撮影できなかったため"
                 "リプレイのみ版から外します"
                 "（録画映像は入れません。理由は制作履歴に記録します）")
    return _capture_record(replay_root,raw),diag


def _parent_aspect(manifest):
    """Aspect a revision must render in: the parent manifest's first
    segment row ("aspect"), or "16:9" for old manifests (no aspect
    key) and empty segment lists. Unknown values fail loudly.
    A revision never changes the orientation: a horizontal parent
    stays horizontal, a vertical parent stays vertical."""
    rows=manifest.get("segments") or []
    if rows:
        aspect=rows[0].get("aspect",ASPECT_HORIZONTAL)
        if aspect not in (ASPECT_HORIZONTAL,ASPECT_VERTICAL):
            raise PlanError("旧制作履歴の縦横が不正です")
        return aspect
    return ASPECT_HORIZONTAL


def _engine(ffmpeg,ffprobe):
    return {"renderer":RENDERER_VERSION,"ffmpeg":_file_info(ffmpeg),"ffprobe":_file_info(ffprobe)}


def _engine_for_compare(engine):
    """Engine dict without the encoder keys, for _load_parent identity.

    The encoder keys (encoder / encoder_policy) are part of the engine
    recorded in a new manifest, but they are NOT part of the
    renderer/tool identity: _engine() itself never adds them, so a
    fresh engine has none, while a stored engine may have them.
    Comparing them directly would HOLD every new manifest. The cache
    key (_key) still uses the full stored engine, so encoder
    consistency of the parent's segments is enforced there; this
    comparison only checks renderer + tools.
    """
    return {k:v for k,v in engine.items() if k not in ("encoder","encoder_policy")}


def _resolve_production_encoder(project,ffmpeg):
    """Resolve the encoder for a production, failing early when needed.

    Returns (encoder, probe_reason). An explicit "nvenc" policy raises
    PlanError here -- before any 3D filming -- when NVENC is
    unavailable, so the user is not left with filmed footage from a
    production that cannot use the encoder they asked for. "auto"
    falls back to libx264 with a reason; "cpu" never probes.
    """
    return resolve_encoder(project.get("encoder_policy","auto"),ffmpeg)


def _snapshot(project):
    # Capture approval/model options never persist as reusable authorization.
    # manual_events_json is kept (step 6): it is the INPUT file for
    # revise_events(), which re-plans from the current manual file. It is
    # deliberately NOT fingerprinted (_fingerprints covers only the
    # immutable inputs): the user edits this file between produce() and
    # revise_events(), so a hash check would wrongly block the revision.
    # input_mode / auto_sync / sync_method are kept too: they are mode
    # flags, not authorization, and prepare() needs them after the
    # snapshot (dropping input_mode would make a recording-only project
    # fall back to both-mode requirements; dropping auto_sync would make
    # prepare() fail with "choose exactly one..." when no sync was
    # pre-detected by the GUI).
    # climax_override / climax_align are kept too (climax feature):
    # revise_events() re-plans with the current manual file, and the
    # finale must keep the same climax alignment the user chose.
    # music_section_auto is kept too (music-section feature): without
    # it, a re-plan would silently fall back to the manual section
    # instead of re-selecting the section from the (possibly changed)
    # kills. The selection is deterministic, so a re-plan only changes
    # the section when the kills changed.
    # encoder_policy is kept too (NVENC feature): the rendering
    # encoder is a production choice, not authorization, and
    # _render_bundle needs it after the snapshot.
    # output_mode is kept too (Shorts feature): produce() needs it
    # after the snapshot to decide which orientations to render.
    # multiangle is kept too (multi-angle feature): produce()
    # needs it after the snapshot; absent means the default ON.
    # replayonly is kept too (replay-only version): same deal.
    # project_preset is kept too (one-click feature): the name of the
    # preset the values came from, recorded in the manifest only.
    # produce() never uses it; it is not fingerprinted and does not
    # affect the cache key.
    if not isinstance(project,dict) or not project:
        raise PlanError("制作情報が空です")
    allowed=("schema","recording","music","events_json","replay","reference","sync","clock_ocr",
             "player_aliases","music_start","music_duration","preferences","beats","manual_events_json",
             "input_mode","auto_sync","sync_method","climax_override","climax_align","music_section_auto","encoder_policy","output_mode","project_preset","dor_clips","optional_tools","multiangle","replayonly","hp_bars")
    p={key:copy.deepcopy(project[key]) for key in allowed if key in project}
    for name in ("recording","music","events_json","replay","reference","manual_events_json"):
        path=p.get(name)
        if path and not (name=="reference" and isinstance(path,str) and path.startswith(("http://","https://"))):
            p[name]=str(media.local_file(path))
    return p


def _plan_check(plan,source,music,start,ffprobe):
    if not isinstance(plan,dict) or not plan.get("shots"):
        raise PlanError("制作計画が不正です")
    start=media._finite_number(start,"楽曲の開始位置")
    if start<0:
        raise PlanError("楽曲の開始位置が不正です")
    music_info=media.probe(music,ffprobe)
    media.stream(music_info,"audio")
    if not source:
        # Replay-only: no recording to probe. The source length is the
        # replay length from the plan's sync anchors (identity sync:
        # video1 == match1 == replay length, frame-quantized). There is
        # no whole-source game audio to check -- the game audio comes
        # from the per-shot filmed WAV, verified per segment by
        # verify_segment. The shot/frame checks below are shared.
        anchors=plan.get("capture_handoff",{}).get("sync_anchors",{})
        sv=number(anchors.get("video1"),"replay length anchor")
        shots=media._validate_plan(plan,int(sv*FPS+1e-6),int((media.duration(music_info,"audio")-start)*FPS+1e-6))
    elif any(s.get("source_file") for s in plan.get("shots",[])):
        # Multi-source (dor clips): validate each shot against its
        # own file.  A clip without audio renders silent game audio
        # (music only); a present audio track must cover the shot.
        media.stream(music_info,"audio")
        shots=media._validate_plan(
            plan,0,int((media.duration(music_info,"audio")-start)*FPS+1e-6),
            multi_source=True)
        probed={}
        for shot in shots:
            path=shot.get("source_file") or source
            if path not in probed:
                probed[path]=media.probe(media.local_file(path),ffprobe)
            info=probed[path]
            if shot["source_end"]/FPS>media.duration(info,"video")+.05:
                raise PlanError("クリップの映像範囲が不足しています。フォルダを読み込み直してください")
            try:
                sa=media.duration(info,"audio")
            except Exception:
                sa=None
            if sa is not None and shot["source_end"]/FPS>sa+.05:
                raise PlanError("クリップの音声範囲が不足しています")
    else:
        source_info=media.probe(source,ffprobe);music_info=media.probe(music,ffprobe)
        media.stream(source_info,"audio");media.stream(music_info,"audio")
        # Ensure original audio covers the used recording interval, not just a
        # present stream. Don't silently pad a truncated source track.
        sv=media.duration(source_info,"video");sa=media.duration(source_info,"audio")
        shots=media._validate_plan(plan,int(sv*FPS+1e-6),int((media.duration(music_info,"audio")-start)*FPS+1e-6))
        if any(s["source_end"]/FPS>sa+.01 for s in shots):raise PlanError("録画の音声範囲が不足")
    ids=[s.get("shot_id") for s in shots]
    if (len(set(ids))!=len(ids) or any(not isinstance(s,str) or not s.startswith("shot-") or
        not s[5:].isascii() or not s[5:].isdigit() or len(s)>16 for s in ids)):
        raise PlanError("制作ショットID不正")
    for shot in shots:
        times=[e["output_frame"] for e in shot["events"]]
        if any(type(v) is not int for v in times) or times!=sorted(times):raise PlanError("イベント順序が不正")
    return shots


def _key(shot,style,capture,assets,engine):
    # Replay-only productions have no "recording" asset; the filmed
    # take is the input instead. Use .get() so the hash input is
    # identical for both-mode (recording sha present) and well-defined
    # for replay-only (recording None, capture record carries the take
    # video/audio hashes). Changing the both-mode dict would break
    # cache reuse for every existing parent manifest, so the both-mode
    # shape is untouched.
    v={"shot":shot,"style":style,"capture":capture,
       "recording":assets.get("recording",{}).get("sha256"),"engine":engine}
    return hashlib.sha256(_canonical(v).encode()).hexdigest()


def _copy_verified(src,dst,info):
    # fix63 speed: hash the source once and the copy once.
    # _file_info already stats before/after its own read, so
    # the old third hash (source again after the copy) only
    # re-read a multi-hundred-MB take to re-prove the same
    # bytes; every version root copies every take, so this
    # was 3 full reads per take per version.
    if not _same(_file_info(src),info) or dst.exists():raise PlanError("既存成果・再利用素材のハッシュHOLD")
    with src.open("rb") as f,dst.open("xb") as g:shutil.copyfileobj(f,g,1024*1024)
    if not _same(_file_info(dst),info):
        raise PlanError("再利用素材のreadback不一致")


def _capture_record(root,captures):
    result={}
    for sid,record in captures.items():
        fixed=sid+"-capture.mp4";wav=sid+"-capture.wav"
        if record.get("video")!=fixed or record.get("audio")!=wav:
            raise PlanError("3D撮影素材名不正")
        # fix63 speed: a caller that just made a verified copy
        # into this root passes the already-proven info; do
        # not hash the same take again.  Fresh filming records
        # carry no info and are hashed here as before.
        result[sid]={"video":fixed,"audio":wav,
                     "video_info":record.get("video_info")
                         or _file_info(root/fixed),
                     "audio_info":record.get("audio_info")
                         or _file_info(root/wav),
                     "qa":record["qa"]}
    return result


_CAPTURE_QA_STATUSES=("PASS_CAPTURE_MEASUREMENT_ONLY",
                      "PASS_GAME_RECORDING_MEASUREMENT_ONLY")


def _verify_capture_entries(root,entries,ids):
    if not isinstance(entries,dict) or not set(entries)<=set(ids):raise PlanError("撮影履歴が不正")
    for sid,row in entries.items():
        # fix58: game-side recording takes carry their own QA
        # status; accepting only the conventional one killed the
        # first all-game-recording production (1013) after filming.
        if (row.get("video")!=sid+"-capture.mp4" or row.get("audio")!=sid+"-capture.wav" or
            row.get("qa",{}).get("status") not in _CAPTURE_QA_STATUSES or
            not _same(_file_info(root/row["video"]),row["video_info"]) or
            not _same(_file_info(root/row["audio"]),row["audio_info"])):
            raise PlanError(
                f"撮影履歴のreadback不一致（{sid}／QA "
                f"{row.get('qa',{}).get('status')}）")



def _segment_workers(count,encoder=None):
    """Parallel segment renders (fix44; fix59 default 2 -> 3).

    Each worker runs at most one FFmpeg encode at a time (the
    stabilisation intermediate, when used, finishes before the
    segment encode starts), so the worker count is also the
    concurrent NVENC session count.  GeForce NVENC session limits
    are driver-dependent (2 on old drivers, 3+ on current ones;
    GTX 1070 Ti included), so the NVENC cap is 3 -- and if a
    driver still refuses a third session, render_checked retries
    that one segment with libx264 and records encoder_fallback,
    so production completes instead of dying.  CPU (libx264,
    -threads 4 per segment) keeps the old cap of 4.
    MONTAGE_SEGMENT_WORKERS overrides the default within the cap;
    =1 restores the sequential path."""
    cap=3 if encoder=="h264_nvenc" else 4
    raw=os.environ.get("MONTAGE_SEGMENT_WORKERS")
    if raw is None:
        workers=3
    else:
        try:
            workers=int(raw)
        except ValueError:
            workers=3
    return max(1,min(workers,cap,count))


# --- fix59 B: kill text abolished --------------------------------
# Aimin 2026-12-14: no kill callout text, ever.  The drawtext/ASS
# code path stays in production_render (old manifests still
# validate), but production strips the flag from every style and
# forces callout=False at every entry point, and the auto
# presentation no longer creates one (presentation intensity 0).
def _callout_diag():
    return {"enabled":False,"status":"disabled_fix59",
            "reason":"キル表示は廃止しました（fix59）"}


def _style_has_callout(style):
    if not isinstance(style,dict):
        return False
    if style.get("callout"):
        return True
    pres=style.get("presentation")
    return isinstance(pres,dict) and bool(pres.get("callout"))


def _strip_callout_style(style):
    """Copy of a style with every kill-callout marker removed."""
    out=copy.deepcopy(style)
    if isinstance(out,dict):
        out.pop("callout",None)
        pres=out.get("presentation")
        if isinstance(pres,dict):
            pres.pop("callout",None)
            selection=pres.get("selection")
            if isinstance(selection,dict):
                for key in ("chosen","dropped"):
                    if isinstance(selection.get(key),list):
                        selection[key]=[name for name in selection[key]
                                        if name!="callout"]
    return out


def _strip_callout_styles(styles):
    return {sid:_strip_callout_style(style)
            for sid,style in styles.items()}


# --- fix59 C: only multiangle + replayonly -----------------------
def _version_mode(project,opts):
    """Which versions produce() makes (fix59).

    "two_versions": combined filming production -- ONLY the
    multiangle and replayonly versions; the normal mixed
    (recording + 3D cutaway) bundle is not rendered and the
    plain <stem>.mp4 is not produced.  The primary result
    (output/manifest/qa) points at the replayonly version, or
    at multiangle when replayonly failed.
    "replay_only_input": input_mode=replay_only -- the primary
    bundle already IS the replay-only version, plus multiangle.
    "single": no filming (recording-only / dor-only / scan) --
    neither 3D version can exist, so the one recording version
    is produced as before; this is the documented exception."""
    filming=opts is not None and opts.get("scope")!="scan"
    if not filming:
        return "single"
    if project.get("input_mode")=="replay_only":
        return "replay_only_input"
    if project.get("input_mode")=="recording_only":
        return "single"  # produce() rejects filming here anyway
    return "two_versions"


def _versions_diag(mode,primary_version,produced):
    return {"schema":"AC_MONTAGE_VERSIONS_FIX59","mode":mode,
            "normal_mixed_produced":mode=="single",
            "primary_version":primary_version,
            "produced":list(produced),
            "filming":"通常テイクを複数視点版の角度0とリプレイのみ版で"
                      "共有します（fix63テイク統合、4ショットで14→10"
                      "テイク）。専用リプレイのみテイクは通常撮影して"
                      "いないショットだけです",
            "callout":_callout_diag()}


def _phase_summary(phase):
    # fix63: finer breakdown (fingerprint / direction /
    # per-version finish) so the next speed decision reads
    # where the minutes actually went.
    labels=(("scan_seconds","イベント取得"),
            ("fingerprint_seconds","素材確認"),
            ("prepare_seconds","計画（曲・ビート解析含む）"),
            ("music_section_seconds","楽曲区間選択"),
            ("music_analysis_seconds","ビート解析"),
            ("direction_seconds","演出設計"),
            ("capture_seconds","撮影（録画・変換・検証の合計）"),
            ("multiangle_composite_seconds","複数視点の合成"),
            ("replayonly_prepare_seconds","リプレイのみ版の準備"),
            ("normal_render_seconds","通常版の書き出し"),
            ("multiangle_render_seconds","複数視点版の書き出し"),
            ("multiangle_finish_seconds","複数視点版の確定"),
            ("replayonly_render_seconds","リプレイのみ版の書き出し"),
            ("replayonly_finish_seconds","リプレイのみ版の確定"),
            ("total_seconds","合計"))
    parts=[f"{label} {phase[key]:.1f}秒" for key,label in labels
           if isinstance(phase.get(key),(int,float))]
    return "所要時間："+"／".join(parts) if parts else ""


# fix63: single garbage-frame detect -> repair -> recheck
# on the FINAL mp4.  1842 measured ~20 deterministic
# one-frame go-and-return frames in the finished video
# while every take-level check passed, and retakes
# reproduce them at the same timestamps, so the check
# belongs on the candidate that is about to be published,
# judged by COUNT (a ratio hides 20 bad frames in a long
# video and flags 1 dissolve frame in a short one).
# camera_diagnostics.detect_and_repair_single_frame_
# glitches() does the whole pass: measure the whole file
# cheaply, repair in place (prev/next blend, CRF12
# re-encode, audio copied) only when glitches exist, and
# re-measure.  Count judgement, recorded in the QA record:
#   detected 0            -> file untouched, PASS
#   1..repair_max_count   -> repaired, recheck 0 = PASS
#                            (status REPAIRED)
#   over the cap, repair
#   failure, or glitches
#   remaining             -> WARN_GARBAGE_FRAMES, the
#                            candidate ships as-is (never
#                            stop a finished production;
#                            a re-shoot cannot fix a
#                            deterministic glitch)
#   unmeasurable          -> NOT_MEASURED, ships as-is
# The re-encode only happens when a glitch was actually
# detected, so a clean final MP4 keeps its original
# encode bit-for-bit.
_GARBAGE_FRAME_WARN_COUNT=2


def _final_frame_flicker(candidate,ffmpeg,progress):
    """QA record for the final-MP4 garbage-frame pass.

    Detect -> repair -> recheck via camera_diagnostics;
    the record carries detected / repaired / remaining
    counts and the count judgement so the manifest shows
    exactly what was found and what was done.  Never
    raises: a measurement/repair failure is a WARN record,
    not a stopped production.
    """
    record={"status":"NOT_MEASURED","garbage_frame_count":None,
            "detected_count":None,"repaired_count":None,
            "remaining_count":None,
            "warn_over":_GARBAGE_FRAME_WARN_COUNT,
            "judgement":("検出0=無変更でPASS／修復上限以内="
                         "修復して再検査0でPASS／上限超過・"
                         "修復失敗・残存=WARN（映像はそのまま）"),
            "passed":None}
    try:
        from . import camera_diagnostics
        detect_repair=(camera_diagnostics
                       .detect_and_repair_single_frame_glitches)
    except Exception as exc:
        record["error"]=str(exc) or exc.__class__.__name__
        return record
    record["measure"]="detect_and_repair_single_frame_glitches"
    _t0=time.monotonic()
    try:
        stats=detect_repair(candidate,ffmpeg)
    except Exception as exc:
        record["seconds"]=round(time.monotonic()-_t0,3)
        record["error"]=str(exc) or exc.__class__.__name__
        # Re-measure so the record still carries the count
        # judgement (over-cap vs remaining-after-repair vs
        # unmeasurable).  The candidate is untouched when
        # the count was over the repair cap; after a
        # partial repair it holds the repaired file.
        remaining=None
        try:
            check=camera_diagnostics.measure_single_frame_glitches(
                candidate,ffmpeg)
        except Exception:
            check=None
        if isinstance(check,dict):
            remaining=check.get("detected_count")
            record["stats"]=check
            record["repair_max_count"]=check.get(
                "repair_max_count")
            record["repairable"]=check.get("repairable")
            record["glitch_frame_indices"]=check.get(
                "glitch_frame_indices")
        if remaining is None:
            return record  # NOT_MEASURED
        record["remaining_count"]=remaining
        record["garbage_frame_count"]=remaining
        record["status"]="WARN_GARBAGE_FRAMES"
        record["passed"]=False
        progress("最終映像の確認：単発のゴミフレームが"
                 f"{remaining}枚残っています（{record['error']}）。"
                 "制作履歴のQAに記録し、映像はそのまま出します"
                 "（再撮影では直らないため）")
        return record
    record["seconds"]=round(time.monotonic()-_t0,3)
    if not isinstance(stats,dict):
        return record
    record["stats"]=stats
    detected=stats.get("detected_count")
    repaired=stats.get("repaired_count")
    remaining=stats.get("remaining_count")
    record["detected_count"]=detected
    record["repaired_count"]=repaired
    record["remaining_count"]=remaining
    record["garbage_frame_count"]=remaining
    record["repair_max_count"]=stats.get("repair_max_count")
    record["repairable"]=stats.get("repairable")
    record["glitch_frame_indices"]=stats.get(
        "glitch_frame_indices")
    if repaired:
        # The repair re-encodes (libx264 CRF12, audio
        # copied); say so, since qa["video_encoder"] still
        # names the segment encoder.
        record["repair_encoder"]="libx264_crf12"
        record["repair_mode"]=stats.get("mode")
        record["repair_seconds"]=stats.get("repair_seconds")
    if remaining==0 and not detected:
        record["status"]="PASS"
        record["passed"]=True
    elif remaining==0 and repaired:
        record["status"]="REPAIRED"
        record["passed"]=True
        progress("最終映像の確認：単発のゴミフレーム"
                 f"{detected}枚を検出し、{repaired}枚を修復"
                 "しました（再検査で0枚）")
    else:
        record["status"]="WARN_GARBAGE_FRAMES"
        record["passed"]=False
        progress("最終映像の確認：単発のゴミフレームが"
                 f"{remaining}枚残っています。"
                 "制作履歴のQAに記録し、映像はそのまま出します")
    return record


def _render_bundle_once(root,project,plan,styles,captures,assets,engine,ffmpeg,ffprobe,start,stop,progress,
                   *,parent=None,parent_root=None,changed=None):
    if not isinstance(project,dict) or not isinstance(styles,dict) \
            or not styles or not isinstance(captures,dict):
        raise PlanError("制作情報が不正です")
    replay_only=project.get("input_mode")=="replay_only"
    # Replay-only version (Aimin 2026-12-12): a transient flag
    # like _render_aspect.  Shots with a 3D take render from
    # the take alone (no recording footage, no cutaway
    # switching); a shot whose take is missing falls back to
    # the recording render below and is recorded in the
    # plan["replayonly"] diagnostics by produce().
    replay_bundle=bool(project.get("_replayonly_bundle"))
    shots=_plan_check(plan,project.get("recording") if not replay_only else None,project["music"],start,ffprobe)
    # fix26-10: segments + candidate must fit before drawing starts.
    ensure_disk_space(root,estimate_production_bytes(
        plan["duration_frames"],aspects=1,capture=bool(captures)))
    ids=[s["shot_id"] for s in shots]
    _verify_capture_entries(root,captures,ids)
    if set(styles)!=set(ids):raise PlanError("演出計画の対応不一致")
    # fix59 B: kill text abolished -- strip it here as the last
    # guard, whatever the caller passed.  A parent segment that
    # still has the text baked in then fails the cache-key check
    # below instead of being silently reused with the text.
    styles=_strip_callout_styles(styles)
    # NVENC: the encoder policy lives in the project dict (kept by
    # _snapshot), so it is read here instead of a new parameter --
    # _render_bundle's signature must stay exactly as before, because
    # existing tests mock it with the old signature. The encoder for
    # this production is resolved once (the probe is cached, so
    # render_checked resolves to the same one). It is used only for
    # the parent-reuse check below and the qa record; the per-segment
    # render goes through render_checked with the policy, which also
    # handles the NVENC->libx264 retry.
    encoder_policy=project.get("encoder_policy","auto")
    current_encoder,probe_reason=resolve_encoder(encoder_policy,ffmpeg)
    # Shorts: the aspect this bundle renders in. Like the encoder
    # policy, it is read from the project dict instead of a new
    # parameter -- _render_bundle's signature must stay exactly as
    # before, because existing tests mock it with the old signature.
    # produce()/revise() pass it as a transient project key
    # "_render_aspect" (never persisted in the manifest project).
    # Default is horizontal; unknown values fail loudly.
    aspect=project.get("_render_aspect",ASPECT_HORIZONTAL)
    if aspect not in (ASPECT_HORIZONTAL,ASPECT_VERTICAL):
        raise PlanError("縦横の指定が不正です（16:9 / 9:16）")
    tag="縦版 " if aspect==ASPECT_VERTICAL else ""
    encode_progress=EncodeProgress(progress,shots,tag)
    audio_probe={}
    # fix64: a bundle whose captures carry the multiangle
    # marker is the multiangle (normal) version and renders
    # the recording/3D contrast structure; replayonly stays
    # all-3D and the plain mixed bundle keeps its accent
    # cutaway.  Unfilmed shots in a multiangle bundle are
    # recording-filled and recorded as such.
    multiangle_bundle=any(_multiangle_base(c)
                          for c in captures.values())
    # fix44 speed: segments render in parallel (FFmpeg subprocess
    # work; fix59: 3 workers by default, NVENC-capped -- see
    # _segment_workers).  MONTAGE_SEGMENT_WORKERS=1 restores the
    # old sequential path.
    def render_one(index_shot):
        _render_t0=time.monotonic()
        i,shot=index_shot
        _stop(stop);sid=shot["shot_id"];name=f"segment-{i:04d}.mov"
        style=validate_style(styles[sid]);capture=captures.get(sid)
        key=_key(shot,style,capture,assets,engine)
        n=shot["output_end"]-shot["output_start"]
        # fix64: planned per-shot source partition (diagnostics
        # + the actual overlay ranges for multiangle).  A
        # fallback below replaces actual_source_ranges.
        _rec_source,_rec_available,_rec_reason=\
            _recording_source(project,shot)
        if replay_bundle and capture is None:
            raise PlanError(
                "リプレイのみ版に3D撮影のないショットは"
                f"入れられません（{sid}）")
        # A multiangle capture in a replay_only *input* is the
        # multiangle sibling bundle: no recording material, so
        # its contrast plan is the all-3D fallback (recorded),
        # not the replayonly primary.
        _is_multiangle_shot=(capture is not None
                             and _multiangle_base(capture)
                             and not replay_bundle)
        if _is_multiangle_shot:
            _kind="multiangle"
        elif replay_only or (replay_bundle
                             and capture is not None):
            _kind="replayonly"
        elif capture is not None:
            _kind="mixed"
        else:
            _kind="recording"
        planned_source_ranges=_planned_source_ranges(
            shot,kind=_kind,is_first=i==0,
            is_finale=(bool(shot.get("finale_tail"))
                       or i==len(shots)-1),
            recording_available=_rec_available)
        actual_source_ranges=planned_source_ranges
        # Parent reuse: the cache key must match (as before) AND the
        # parent segment must have used the same encoder AND the same
        # aspect. Encoder and aspect are new dimensions recorded in
        # the segment row, not in _key (its dict shape must not
        # change). A missing encoder/aspect key (old manifest) is a
        # mismatch -> re-render, never reuse.
        reuse=False
        old=None
        if parent is not None and sid not in changed:
            old=parent["segments"][i]
            if old["shot_id"]!=sid or old["filename"]!=name or old["cache_key"]!=key:
                raise PlanError("未変更区間の依存hash不一致")
            reuse=(old.get("encoder")==current_encoder and old.get("aspect")==aspect)
            # fix64: a pre-contrast multiangle segment (all-3D,
            # no/different source_ranges) must not be reused
            # for the contrast structure even when its cache
            # key still matches; re-render that shot instead.
            if reuse and _kind=="multiangle" \
                    and old.get("source_ranges") \
                    !=planned_source_ranges:
                reuse=False
        if reuse:
            encode_progress.segment_start(i,len(shots))
            _copy_verified(parent_root/name,root/name,old["file"])
            qa=verify_segment(root/name,n,ffmpeg,ffprobe,aspect)
            row={**old,"qa":qa,"reused":True}
            encode_progress.segment_done(i,len(shots),n)
        elif (replay_only or (replay_bundle
                              and capture is not None)) \
                and not _is_multiangle_shot:
            # Filming-only: every shot must have a filmed take (there is
            # no recording to fall back to). A missing take stops the
            # production instead of silently rendering a wrong shot.
            # The game audio comes from the filmed WAV, aligned by the
            # native audio offset recorded in the capture QA.
            if capture is None:
                raise PlanError(f"リプレイモードでは全ショットの3D撮影が必要です（{sid} の撮影がありません）")
            encode_progress.segment_start(i,len(shots))
            offset=capture.get("qa",{}).get("native_audio_offset",0.)
            head=_capture_head_offset(capture)
            try:
                row=render_checked(None,shot,root,name,ffmpeg,ffprobe,style,
                               capture=root/capture["video"],
                               capture_audio=root/capture["audio"],
                               # The video head seek (capture_offset)
                               # shifts the filmed footage earlier by
                               # `head`; seek the native WAV by the
                               # same amount or game audio would lead
                               # the picture by the correction.
                               capture_audio_offset=min(3.,offset+head),
                               capture_offset=head,
                               capture_duplicate_ratio=_capture_duplicate_ratio(capture),
                               encoder_policy=encoder_policy,aspect=aspect,
                               progress_fraction=encode_progress.segment_fraction(i,len(shots),n))
            except media.MediaError as exc:
                # fix86: replayonly purity beats completeness --
                # a black take fails this version (multiangle
                # still ships) instead of recording-filling it.
                # fix45's recording supplement is abolished.
                raise
            encode_progress.segment_done(i,len(shots),n)
            row.update({"shot_id":sid,"filename":name,"cache_key":key,"file":_file_info(root/name),"reused":False})
        elif _is_multiangle_shot:
            # fix64 contrast structure: the recording (original
            # framing size) carries the opening / transition,
            # the 3D composite is overlaid on the climax ranges
            # (kill / finale) through the existing cutaway
            # overlay.  Both inputs are synced to the same
            # match instant and the ranges partition the shot,
            # so match time only moves forward and the kill is
            # shown once, in 3D.  Without recording material
            # the shot falls back to all-3D (filming-only path,
            # capture WAV audio), recorded.  Unfilmed shots (no
            # capture) keep the recording picture below, and a
            # sustained-black composite falls back to the
            # recording picture for that shot, recorded.
            encode_progress.segment_start(i,len(shots))
            shot_source=_rec_source
            has_audio=True
            if _rec_available and shot.get("source_file"):
                if shot_source not in audio_probe:
                    try:
                        media.stream(media.probe(
                            media.local_file(shot_source),ffprobe),
                            "audio")
                        audio_probe[shot_source]=True
                    except Exception:
                        audio_probe[shot_source]=False
                has_audio=audio_probe[shot_source]
            try:
                if _rec_available:
                    row=render_checked(
                        shot_source,shot,root,name,ffmpeg,ffprobe,
                        style,
                        capture=root/capture["video"],
                        capture_offset=
                            _capture_head_offset(capture),
                        capture_duplicate_ratio=
                            _capture_duplicate_ratio(capture),
                        capture_ranges=[
                            (r["start_frame"],r["end_frame"])
                            for r in planned_source_ranges
                            if r["source"]=="3d"],
                        encoder_policy=encoder_policy,
                        aspect=aspect,
                        source_has_audio=has_audio,
                        progress_fraction=
                            encode_progress.segment_fraction(
                                i,len(shots),n))
                    row["multiangle_base"]=MULTIANGLE_CONTRAST_BASE
                    row["multiangle_structure"]=(
                        "recording_opening_transition_3d_climax")
                else:
                    offset=capture.get("qa",{}).get(
                        "native_audio_offset",0.)
                    head=_capture_head_offset(capture)
                    row=render_checked(
                        None,shot,root,name,ffmpeg,ffprobe,style,
                        capture=root/capture["video"],
                        capture_audio=root/capture["audio"],
                        capture_audio_offset=min(3.,offset+head),
                        capture_offset=head,
                        capture_duplicate_ratio=
                            _capture_duplicate_ratio(capture),
                        encoder_policy=encoder_policy,
                        aspect=aspect,
                        progress_fraction=
                            encode_progress.segment_fraction(
                                i,len(shots),n))
                    row["multiangle_base"]=MULTIANGLE_ALL_3D_BASE
                    row["multiangle_structure"]="all_3d_fallback"
                    row["multiangle_fallback_reason"]=_rec_reason
            except media.MediaError as exc:
                if "sustained black" not in str(exc) \
                        or not _rec_available:
                    raise
                progress(f"複数視点版 {sid} の3D映像が黒いため"
                         f"録画映像で補います（{exc}）")
                row=render_checked(
                    shot_source,shot,root,name,ffmpeg,ffprobe,style,
                    capture=None,encoder_policy=encoder_policy,
                    aspect=aspect,source_has_audio=has_audio,
                    progress_fraction=
                        encode_progress.segment_fraction(
                            i,len(shots),n))
                row["multiangle_base"]="recording_fallback_black"
                row["multiangle_structure"]="recording_fallback"
                row["multiangle_fallback_reason"]=str(exc)
                actual_source_ranges=_whole_source_range(
                    shot,"recording","recording_fallback_black")
            encode_progress.segment_done(i,len(shots),n)
            row.update({"shot_id":sid,"filename":name,"cache_key":key,"file":_file_info(root/name),"reused":False,
                        "source_file":shot.get("source_file"),
                        "source_kind":shot.get("source_kind"),
                        "source_clip":shot.get("source_clip"),
                        "sync_basis":shot.get("sync_basis"),
                        "source_has_audio":has_audio})
        else:
            encode_progress.segment_start(i,len(shots))
            shot_source=shot.get("source_file") \
                or project.get("recording")
            if not shot_source:
                raise PlanError(
                    f"{sid} は3D撮影も録画素材もないため"
                    "描画できません")
            if capture is None and (multiangle_bundle
                                    or replay_bundle):
                actual_source_ranges=_whole_source_range(
                    shot,"recording",
                    "recording_fallback_unfilmed")
            has_audio=True
            if shot.get("source_file"):
                if shot_source not in audio_probe:
                    try:
                        media.stream(media.probe(
                            media.local_file(shot_source),ffprobe),"audio")
                        audio_probe[shot_source]=True
                    except Exception:
                        audio_probe[shot_source]=False
                has_audio=audio_probe[shot_source]
            row=render_checked(shot_source,shot,root,name,ffmpeg,ffprobe,style,
                               capture=root/capture["video"] if capture else None,
                               capture_offset=_capture_head_offset(capture) if capture else 0.,
                               capture_duplicate_ratio=_capture_duplicate_ratio(capture),
                               encoder_policy=encoder_policy,aspect=aspect,
                               source_has_audio=has_audio,
                               progress_fraction=encode_progress.segment_fraction(i,len(shots),n))
            encode_progress.segment_done(i,len(shots),n)
            row.update({"shot_id":sid,"filename":name,"cache_key":key,"file":_file_info(root/name),"reused":False,
                        "source_file":shot.get("source_file"),
                        "source_kind":shot.get("source_kind"),
                        "source_clip":shot.get("source_clip"),
                        "sync_basis":shot.get("sync_basis"),
                        "source_has_audio":has_audio})
        row["aspect"]=aspect
        # fix64 diagnostics: every shot records which material
        # (recording / 3d) shows in which range, with match
        # frames proving time only moves forward.
        row["source_ranges"]=actual_source_ranges
        _hitstop=_hitstop_local(shot)
        if _hitstop:
            row["hitstop_candidates"]=_hitstop
        # cutaway_ranges keeps its meaning (the 3D overlay
        # ranges; camera diagnostics measure over them): the
        # contrast climax ranges for multiangle, the accent
        # ranges for the mixed bundle, [] when the whole shot
        # is one material (all-3D / recording-only).
        if replay_bundle or replay_only and not _is_multiangle_shot:
            row["cutaway_ranges"]=[]
        elif capture:
            ranges3d=[[r["start_frame"],r["end_frame"]]
                      for r in actual_source_ranges
                      if r["source"]=="3d"]
            row["cutaway_ranges"]=(
                [] if ranges3d==[[0,n]] else ranges3d)
        else:
            row["cutaway_ranges"]=[]
        # fix63 phase detail: wall time of this segment
        # (encode + readback QA, or the verified reuse copy).
        row["render_seconds"]=round(
            time.monotonic()-_render_t0,3)
        return row
    # fix59 D4: default 3 workers, capped by encoder (NVENC
    # session limit); fix59 D3: phase timers for segments and
    # assemble+final QA, recorded in qa["phase_seconds"].
    workers=_segment_workers(len(shots),current_encoder)
    _t0=time.monotonic()
    if workers>1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows=list(pool.map(render_one,enumerate(shots)))
    else:
        rows=[render_one(pair) for pair in enumerate(shots)]
    segment_seconds=time.monotonic()-_t0
    _stop(stop)
    # fix63 smart-cut: assemble may stream-copy the parts of
    # the segments outside the dissolve windows only when
    # every segment was encoded by the same encoder/profile
    # (a mixed NVENC/libx264 fallback bundle, or segments of
    # unknown origin, keep the full xfade re-encode).
    _encoders={(r.get("encoder"),r.get("encoder_profile"))
               for r in rows}
    segment_encoder=(_encoders.pop()[0]
                     if len(_encoders)==1 else None)
    _t0=time.monotonic()
    candidate,qa=assemble(root,[r["filename"] for r in rows],project["music"],plan,start,ffmpeg,ffprobe,
                          encode_progress.assemble_message,aspect=aspect,
                          progress_fraction=encode_progress.assemble_fraction(),
                          segment_encoder=segment_encoder)
    assemble_seconds=time.monotonic()-_t0
    encode_progress.bundle_done()
    # fix63: single garbage-frame check on the final MP4
    # (count-judged, recorded, never a production stop).
    flicker=_final_frame_flicker(candidate,ffmpeg,progress)
    qa["final_frame_flicker"]=flicker
    qa["phase_seconds"]={
        **(qa.get("phase_seconds") or {}),
        "segment_seconds":round(segment_seconds,3),
        "segment_render_seconds_total":round(sum(
            r.get("render_seconds") or 0 for r in rows),3),
        "segment_render_seconds_max":round(max(
            [r.get("render_seconds") or 0 for r in rows],
            default=0),3),
        "assemble_qa_seconds":round(assemble_seconds,3),
        "final_flicker_seconds":flicker.get("seconds"),
        "segment_workers":workers,
        "segment_encoder":current_encoder}
    qa["callout"]=_callout_diag()
    qa["recording_crop_zoom"]=RECORDING_CROP_ZOOM
    qa["shot_source_ranges"]={
        r["shot_id"]:r.get("source_ranges") for r in rows}
    if multiangle_bundle:
        qa["multiangle_structure"]=(
            "recording_opening_transition_3d_climax")
        qa["multiangle_base"]=(
            MULTIANGLE_CONTRAST_BASE
            if any(r.get("multiangle_base")
                   ==MULTIANGLE_CONTRAST_BASE for r in rows)
            else MULTIANGLE_ALL_3D_BASE)
        qa["multiangle_recording_shots"]=[
            r["shot_id"] for r in rows
            if any(x["source"]=="recording"
                   for x in r.get("source_ranges") or [])]
        qa["multiangle_all_3d_fallback_shots"]=[
            r["shot_id"] for r in rows
            if r.get("multiangle_structure")
            =="all_3d_fallback"]
        qa["multiangle_fallback_reasons"]={
            r["shot_id"]:r["multiangle_fallback_reason"]
            for r in rows
            if r.get("multiangle_fallback_reason")}
        qa["multiangle_recording_fallback_shots"]=[
            r["shot_id"] for r in rows
            if r.get("multiangle_base")
            == "recording_fallback_black"]
    qa["segment_count"]=len(rows)
    qa["reused_segments"]=sum(r["reused"] for r in rows)
    qa["repaired_segments"]=sum(bool(r["automatic_repair"]) and not r["reused"] for r in rows)
    qa["freeze_candidate_shots"]=[r["shot_id"] for r in rows if r["qa"]["freeze_candidate"]]
    qa["captured_shots"]=len(captures)
    # fix45: replay-only shots supplemented with recording
    # footage because the dedicated take was black.
    qa["replayonly_recording_fallback_shots"]=[
        r["shot_id"] for r in rows
        if r.get("replayonly_recording_fallback")]
    if plan.get("truncation"):
        # The montage ended early (filming material ran out/failed,
        # or the music ended): the manifest plan carries the full
        # record; qa mirrors it for a quick look.
        qa["truncation"]=plan["truncation"]
    qa["music_used_seconds"]=plan["duration_frames"]/FPS
    qa["music_scope"]="SELECTED_SHOTS_CONTINUOUS_SECTION_NOT_FULL_TRACK_GUARANTEE"
    qa["capture_visual_review"]="NOT_RUN"
    # NVENC: assemble() hardcodes video_encoder="libx264". Override
    # from the segment rows: the encoder actually used (all rows agree
    # in the normal case; a fallback makes it "mixed"). The probe
    # reason is recorded here in qa, not in the engine: it is free
    # text, and the engine feeds _key(), so free text there would make
    # cache keys unstable.
    encoders={r.get("encoder") for r in rows if r.get("encoder")}
    qa["video_encoder"]=encoders.pop() if len(encoders)==1 else ("mixed" if encoders else "libx264")
    qa["encoder_policy"]=encoder_policy
    qa["encoder_fallback_segments"]=[r["shot_id"] for r in rows if r.get("encoder_fallback")]
    qa["callout_skipped_no_font_segments"]=[r["shot_id"] for r in rows if r.get("callout_skipped_no_font")]
    # Shorts: the aspect this bundle rendered, and the cinema-bars
    # drops (bars are skipped for vertical, design section 4.5).
    qa["aspect"]=aspect
    qa["bars_disabled_vertical_segments"]=[r["shot_id"] for r in rows if r.get("bars_disabled_vertical")]
    # Shorts is a 60-second format: a longer plan still renders in
    # full (the app must not cut it), but the user is warned
    # (design section 4.3). The GUI shows the warning from this flag.
    qa["shorts_over_60s"]=aspect==ASPECT_VERTICAL and plan["duration_frames"]/FPS>60
    if probe_reason:qa["encoder_probe_reason"]=probe_reason
    # fix36-E: how tools() chose this FFmpeg pair (candidates,
    # probe outcomes, generation mismatch) for QA/logs.
    selection=media.tool_selection_detail()
    if selection:qa["ffmpeg_selection"]=selection
    return rows,candidate,qa


def _render_bundle(root,project,plan,styles,captures,assets,engine,ffmpeg,ffprobe,start,stop,progress,
                   *,parent=None,parent_root=None,changed=None):
    """Render one bundle, then (fix88) one VLM critic round.

    Active only when produce() marks the transient project key
    ``_video_critic`` (AI演出 model selected + effects auto);
    MONTAGE_VLM_CRITIC=0 disables, =1 forces.  The critic
    evaluates the assembled candidate with a local vision
    model and boosts weak shots inside existing caps; the
    bundle then re-renders once (unchanged segments reuse
    cache).  Any critic failure keeps the first render.
    Styles are updated in place so the manifest records what
    was actually rendered.
    """
    rows,candidate,qa=_render_bundle_once(
        root,project,plan,styles,captures,assets,engine,ffmpeg,
        ffprobe,start,stop,progress,parent=parent,
        parent_root=parent_root,changed=changed)
    from .video_critic import critic_config,critic_round
    config=critic_config(project)
    enabled=config["enabled"]
    if enabled is None:
        enabled=bool(project.get("_video_critic"))
    if not enabled or changed is not None:
        return rows,candidate,qa
    _stop(stop)
    progress("映像評価AI：完成映像を見て演出を評価中")
    boosted,report=critic_round(
        plan,styles,candidate,ffmpeg,model=config["model"],
        progress=progress)
    qa=dict(qa);qa["video_critic"]=report
    if not report.get("changed_shots"):
        return rows,candidate,qa
    for shot_id,style in boosted.items():
        styles[shot_id]=style
    rows,candidate,qa2=_render_bundle_once(
        root,project,plan,styles,captures,assets,engine,ffmpeg,
        ffprobe,start,stop,progress,parent=parent,
        parent_root=parent_root,changed=changed)
    qa2=dict(qa2);qa2["video_critic"]=report
    return rows,candidate,qa2


def _finish(root,out,candidate,manifest,assets,stop,ffmpeg=None):
    _stop(stop)
    media.verify_candidate(candidate)
    # fix45: a music-only remake manifest may have no events_json
    # (see _remake_bundle); only require it when recorded.
    if not _same(_fingerprints(
            manifest["project"],
            require_events=bool(
                manifest["project"].get("events_json"))),
            assets):raise PlanError("素材の原本変更を検出")
    # fix55: stamp which app source produced this bundle, so a
    # later music-only remake can refuse bundles made before an
    # app update (their plan/segments carry the old look).
    manifest["app_fingerprint"]=_app_fingerprint()
    manifest["output"]={"path":str(out),**_file_info(candidate)}
    # Camera smoothness diagnostics (Aimin 2026-12-12): written in
    # the bundle root and beside the MP4 so the jerk cause can be
    # read without opening the manifest.  Best-effort: diagnostics
    # must never block publishing a finished montage.
    try:
        from .camera_diagnostics import write_report
        write_report(root/"camera-diagnostics.json",
                     manifest.get("plan"),manifest.get("captures"),
                     ffmpeg=ffmpeg,root=root,
                     segments=manifest.get("segments"))
        beside=Path(out).with_name(
            Path(out).stem+".camera-diagnostics.json")
        if not beside.exists():
            write_report(beside,manifest.get("plan"),
                         manifest.get("captures"),
                         ffmpeg=ffmpeg,root=root,
                         segments=manifest.get("segments"))
        manifest["camera_diagnostics"]=str(beside)
    except Exception:
        manifest["camera_diagnostics"]=None
    # Write bundle first, publish the validated MP4 last, create-only.
    _json_write(root/"manifest.json",manifest)
    # This binds the approved candidate. Revision additionally requires the
    # actual external output and absence of HOLD. No post-publication writes.
    _json_write(root/"complete.json",{"schema":SCHEMA,"manifest_sha256":_sha(root/"manifest.json"),
                                     "output_sha256":manifest["output"]["sha256"]})
    _stop(stop)
    try:os.link(candidate,out)
    except OSError as exc:raise PlanError("MP4の安全な確定に失敗（既存出力未変更）") from exc
    return {"status":manifest["status"],"plan":manifest["plan"],"qa":manifest["qa"],
            "manifest":str(root/"manifest.json"),"output":str(out),
            "direction":manifest["direction"],"windows_replay_capture":manifest["windows_replay_capture"],
            "camera_diagnostics":manifest.get("camera_diagnostics"),
            "formal_montage_acceptance":False}


def _hold(root,exc):
    # Never overwrite a previous attempt. Local diagnostic only.
    try:_json_write(root/"hold.json",{"status":"HOLD_NO_RETRY","reason":str(exc)[:1000]})
    except (OSError,ValueError):pass


def _inherited_effects(old):
    """Effects/callout of a parent manifest's requested style, for
    revise()/revise_events() when the caller passes none: a revision
    keeps the parent's effects unless the caller explicitly says
    otherwise (the GUI passes its current section-07 values, which
    win when given). Returns (effects, callout, effects_auto); an
    auto parent stays auto unless the caller explicitly overrides."""
    direction = old.get("direction", {}) if isinstance(old, dict) else {}
    requested = direction.get("requested", {})
    return (requested.get("effects"), bool(requested.get("callout")),
            direction.get("effects_mode") == "auto")


# --- fix44: music-only remake -------------------------------------
# Changing only the music used to re-scan and re-film everything.
# When a finished bundle beside the new output matches the new
# project in everything except the music, produce() reuses its
# plan, filmed takes and rendered segments and only re-assembles
# with the new track (no scan, no filming, no segment encode).
_MUSIC_ONLY_IGNORE = {"music", "music_start", "music_duration",
                      "project_preset", "events_json", "beats"}


def _music_only_parent(out, project, effects, callout,
                       effects_auto, exclude_event_ids,
                       progress=None, two_versions=False):
    """Newest sibling bundle reusable for a music-only change.

    fix55: the bundle must also carry the current app
    fingerprint.  A bundle produced before an app update holds
    the old plan/camera/color in its segments; reusing it would
    silently keep the old look (Aimin 2026-12-14).
    fix59 C: a two-version production has no normal bundle, so
    the reusable parent is a _replayonly (preferred) or
    _multiangle sibling bundle; produce() then re-makes only
    those two versions.  A legacy normal-only bundle is NOT
    reused in two-version mode (its segments are the abolished
    mixed version), so that case films fresh once."""
    if exclude_event_ids:
        return None
    stale_app = False
    candidates = []
    for root in out.parent.glob("*.autocine"):
        manifest = root / "manifest.json"
        if not (root.is_dir() and manifest.is_file()
                and not (root / "hold.json").exists()):
            continue
        if two_versions:
            if root.name.endswith("_replayonly.autocine"):
                rank = 2
            elif root.name.endswith("_multiangle.autocine"):
                rank = 1
            else:
                continue
        else:
            if "_multiangle" in root.name \
                    or "_replayonly" in root.name \
                    or "_shorts" in root.name:
                continue
            rank = 0
        candidates.append((rank, manifest.stat().st_mtime, manifest))
    for _rank, _mtime, manifest in sorted(
            candidates, key=lambda c: (c[0], c[1]), reverse=True):
        try:
            old = _json_read(manifest)
        except Exception:
            continue
        old_project = old.get("project") or {}
        if old_project.get("music") == project.get("music"):
            continue  # same music: a normal fresh production
        keys = (set(old_project) | set(project)) - _MUSIC_ONLY_IGNORE
        # fix45: keys added after the parent was produced (hp_bars
        # joined the snapshot in fix45) compare by their default,
        # so an old bundle without the key still matches.
        defaults = {"hp_bars": False, "multiangle": True,
                    "replayonly": True}
        if any(old_project.get(k, defaults.get(k))
               != project.get(k, defaults.get(k)) for k in keys):
            continue
        direction = old.get("direction") or {}
        requested = direction.get("requested") or {}
        if (direction.get("effects_mode") == "auto") != bool(effects_auto):
            continue
        if not effects_auto and requested.get("effects") != effects:
            continue
        if bool(requested.get("callout")) != bool(callout):
            continue
        if old.get("app_fingerprint") != _app_fingerprint():
            # Everything else matches, but this bundle was made
            # by an older app: its footage is the old look.
            stale_app = True
            continue
        return manifest
    if stale_app and progress is not None:
        progress("アプリ更新前の映像のため、前回分は再利用せず"
                 "最初から制作します（新しいカメラ・色・構成を"
                 "反映するためです）")
    return None


def _remake_bundle(parent_manifest, out, root, project, ffmpeg,
                   ffprobe, stop, progress, *, replay_bundle=False):
    """Re-assemble one finished bundle with the new music only."""
    # fix45: the old output MP4 and the old music/events files are
    # NOT required -- the user may have moved the previous MP4 or
    # replaced the track.  Only the reused material (segments,
    # captures, recording/clips) must still verify.
    _p, old_root, old = _load_parent(
        parent_manifest, ffmpeg, ffprobe,
        music_only_new_music=project["music"])
    # fix55: sibling (multi-angle / replay-only) bundles reach
    # here without _music_only_parent's check; refuse old-app
    # footage here too instead of silently keeping its look.
    if old.get("app_fingerprint") != _app_fingerprint():
        raise PlanError(
            "アプリ更新前の映像のため再利用しません"
            "（通常制作で作り直してください）")
    plan = copy.deepcopy(old["plan"])
    duration = plan["duration_frames"] / FPS
    music_duration = media.duration(
        media.probe(project["music"], ffprobe), "audio")
    if music_duration < duration:
        raise PlanError(
            f"新しい楽曲が動画より短いため再利用できません"
            f"（楽曲{music_duration:.1f}秒／動画{duration:.1f}秒）")
    start = min(float(old.get("music_start") or 0.0),
                max(0.0, music_duration - duration))
    root.mkdir()
    captures = {}
    for sid, record in old["captures"].items():
        _copy_verified(old_root / record["video"],
                       root / record["video"], record["video_info"])
        _copy_verified(old_root / record["audio"],
                       root / record["audio"], record["audio_info"])
        captures[sid] = copy.deepcopy(record)
    aspect = _parent_aspect(old)
    vproject = dict(project)
    vproject["_render_aspect"] = aspect
    if replay_bundle:
        vproject["_replayonly_bundle"] = True
    rows, candidate, qa = _render_bundle(
        root, vproject, plan, old["styles"], captures,
        old["assets"], old["engine"], ffmpeg, ffprobe, start,
        stop, progress, parent=old, parent_root=old_root,
        changed=set())
    qa = dict(qa)
    qa["music_only_remake"] = True
    # fix45: a combined project may carry no events_json (it is
    # generated during a normal produce).  Inherit the parent's
    # when it still exists; when neither exists the plan already
    # carries the events, so fingerprint without requiring it.
    mproject = dict(project)
    if not mproject.get("events_json"):
        old_events = (old.get("project") or {}).get("events_json")
        if old_events and Path(old_events).is_file():
            mproject["events_json"] = old_events
    assets = _fingerprints(
        mproject,
        require_events=bool(mproject.get("events_json")) or False)
    manifest = {"schema": SCHEMA,
                "status": "PASS_LOCAL_MEDIA_CANDIDATE",
                "project": mproject, "assets": assets,
                "engine": old["engine"], "plan": plan,
                # fix59 B: never carry a kill-callout marker into
                # a new manifest (segments with the text baked in
                # already failed the cache-key check above).
                "styles": _strip_callout_styles(old["styles"]),
                "segments": rows,
                "captures": captures, "music_start": start,
                "direction": old["direction"], "qa": qa,
                "parent": {"manifest_sha256": _sha(parent_manifest),
                           "music_only_remake": True},
                "windows_replay_capture":
                    old.get("windows_replay_capture", "NOT_RUN"),
                "formal_montage_acceptance": False}
    return _finish(root, out, candidate, manifest, assets, stop,
                   ffmpeg=ffmpeg)


def produce(project,output,ffmpeg=None,ffprobe=None,*,instruction="",preset="auto",model=None,capture=None,
            effects=None,callout=False,effects_auto=False,stop=None,progress=lambda s:None,exclude_event_ids=None):
    """Produce one montage MP4 (and its manifest) from a project.

    exclude_event_ids (optional): event ids (int or str) the user
    unchecked in the kill list. They are passed to prepare() and
    never enter the plan. The scanner export file itself is NOT
    filtered (the filming identity check needs the full match set).
    """
    if not isinstance(project,dict) or not project:
        raise PlanError("制作情報が空です")
    if not isinstance(instruction,str) or not isinstance(preset,str) \
            or not preset.strip():
        raise PlanError("制作の指示が不正です")
    if effects is not None and not isinstance(effects,dict):
        raise PlanError("エフェクト指定が不正です")
    if type(callout) is not bool or type(effects_auto) is not bool:
        raise PlanError("エフェクト指定が不正です")
    if exclude_event_ids is not None and isinstance(
            exclude_event_ids,(str,bytes,dict)):
        raise PlanError("除外イベントID一覧が不正です")
    if "multiangle" in project and type(project["multiangle"]) is not bool:
        raise PlanError("複数視点版の指定が不正です")
    if "replayonly" in project and type(project["replayonly"]) is not bool:
        raise PlanError("リプレイのみ版の指定が不正です")
    if "hp_bars" in project and type(project["hp_bars"]) is not bool:
        raise PlanError("体力バーの指定が不正です")
    opts=validate_capture_options(capture)
    recording_only=project.get("input_mode")=="recording_only"
    replay_only=project.get("input_mode")=="replay_only"
    if recording_only and opts is not None:
        raise PlanError("録画のみモードでは3D撮影はできません。撮影を「off」にしてください")
    if opts is not None and project.get("sync_method")=="DOR_JSON":
        # Dor-only production never films (combined design 5.1):
        # filming requires the combined same-match verification,
        # whose projects carry COMBINED_DOR_JSON instead.
        raise PlanError("dor.gg録画だけの制作では3D撮影はできません。"
                        "両方使う制作で同じ試合の確認を通してから"
                        "撮影してください")
    if replay_only:
        # Replay-only has no recording: the filmed take IS the footage.
        # Filming is required, and scope must actually film ("scan"
        # only acquires events, no footage). The events_json flow
        # below still applies: with no events_json, collect_event_export
        # runs first (scope first/all), then prepare() + capture_shots.
        if opts is None:
            raise PlanError("リプレイモードでは3D撮影が必要です。撮影を first / all にしてください")
        if opts["scope"] not in ("first","all"):
            raise PlanError("リプレイモードでは撮影 scope は first / all にしてください（scan だけでは映像ができません）")
    if opts is not None and opts["scope"]=="changed":raise PlanError("新規制作はfirst/all/autoのみ")
    # fix59 B: kill text abolished entirely.  The argument stays
    # for signature compatibility but is always forced off.
    if callout:
        progress("キル表示は廃止したため、指定があっても出しません")
    callout=False
    project=_snapshot(project)
    # fix59 C: combined filming makes ONLY multiangle +
    # replayonly; replay-only input makes replayonly (primary)
    # + multiangle.  The old checkboxes can no longer turn the
    # versions off in those modes -- they are the production.
    version_mode=_version_mode(project,opts)
    two_versions=version_mode=="two_versions"
    if two_versions or version_mode=="replay_only_input":
        if project.get("multiangle",True) is not True or (
                two_versions
                and project.get("replayonly",True) is not True):
            progress("制作するのは複数視点版とリプレイのみ版の"
                     "2本だけです（通常の混合版は作りません）")
        project["multiangle"]=True
        if two_versions:
            project["replayonly"]=True
    phase={}
    _produce_t0=time.monotonic()
    # fix79: local Ollama may run in a filming job, but only
    # BEFORE filming (direction/presentation phase below,
    # keep_alive=0 so the model unloads and frees the
    # GTX 1070 Ti before LoL capture).  Exactly one Ollama
    # generation per job: effects_auto uses it for the
    # per-shot presentation choice, otherwise for direction.
    # Shorts: which orientations to render. Validated here (before
    # _output_paths), so a bad output_mode fails fast. "both"
    # validates the vertical output path upfront too, so a name clash
    # fails before any rendering starts.
    mode=output_mode_of(project)
    out,root=_output_paths(output)
    shorts_out=shorts_root=None
    if mode=="both":
        shorts_out,shorts_root=_shorts_paths(out)
    # Multi-angle + replay-only versions.  fix59 C: in combined
    # filming these two are the ONLY versions (no normal mixed
    # bundle, no plain <stem>.mp4); a name clash disables only
    # that one version, and production stops before filming
    # only when both output paths are unusable.  In replay_only
    # input mode the primary bundle already is replay-only, so
    # no duplicate _replayonly file is made.
    multi_enabled=project.get("multiangle",True)
    multi_out=multi_root=None;multi_path_error=None
    if multi_enabled and opts is not None and opts["scope"]!="scan":
        try:
            multi_out,multi_root=_multiangle_paths(out)
        except PlanError as exc:
            multi_path_error=str(exc)
            progress("複数視点版の出力先が使えないため、複数視点版"
                     f"なしで制作します（{exc}）")
    replay_enabled=project.get("replayonly",True)
    replay_out=replay_root=None;replay_path_error=None
    if replay_enabled and not replay_only and opts is not None \
            and opts["scope"]!="scan":
        try:
            replay_out,replay_root=_replayonly_paths(out)
        except PlanError as exc:
            replay_path_error=str(exc)
            progress("リプレイのみ版の出力先が使えないため、"
                     f"リプレイのみ版なしで制作します（{exc}）")
    if two_versions and multi_root is None and replay_root is None:
        raise PlanError(
            "複数視点版とリプレイのみ版の両方の出力先が使えないため"
            "制作を開始しません（通常の混合版は廃止しました）。"
            f"複数視点版：{multi_path_error}／"
            f"リプレイのみ版：{replay_path_error}")
    with production_lock():
        # fix44: music-only change -> reuse the previous bundle
        # (plan, takes, segments); no scan, no filming.  Any
        # mismatch falls through to the normal production below.
        parent_manifest=_music_only_parent(
            out,project,effects,callout,effects_auto,
            exclude_event_ids,progress=progress,
            two_versions=two_versions)
        # fix59 C: in two-version mode there is no normal bundle
        # to re-make (and no vertical normal bundle either), so a
        # music-only change re-makes only the multiangle /
        # replayonly siblings -- also for output_mode="both".
        if parent_manifest is not None and (mode!="both"
                                            or two_versions):
            try:
                rffmpeg,rffprobe=media.tools(
                    ffmpeg,ffprobe,
                    prefer_nvenc=project.get(
                        "encoder_policy","auto")!="cpu")
                progress("音楽だけの変更として、前回の映像を"
                         "再利用します（再スキャン・再撮影なし）")
                result={"multiangle_output":None,
                        "multiangle_manifest":None,
                        "multiangle_qa":None,"multiangle_error":None,
                        "replayonly_output":None,
                        "replayonly_manifest":None,
                        "replayonly_qa":None,"replayonly_error":None,
                        "music_only_remake":True}
                extras={}
                if two_versions:
                    progress("通常の混合版は作らず、複数視点版と"
                             "リプレイのみ版だけ作り直します")
                    stem=parent_manifest.parent.name[:-len(".autocine")]
                    for suffix in ("_multiangle","_replayonly"):
                        if stem.endswith(suffix):
                            stem=stem[:-len(suffix)]
                else:
                    base=_remake_bundle(parent_manifest,out,root,
                                        project,rffmpeg,rffprobe,
                                        stop,progress)
                    result={**base,**result}
                    stem=parent_manifest.parent.name[:-len(".autocine")]
                for suffix,extra_out,extra_root,key in (
                        ("_multiangle",multi_out,multi_root,
                         "multiangle"),
                        ("_replayonly",replay_out,replay_root,
                         "replayonly")):
                    sibling=(out.parent/(stem+suffix+".autocine")
                             /"manifest.json")
                    if extra_out is None or not sibling.is_file():
                        continue
                    try:
                        _t0=time.monotonic()
                        extra=_remake_bundle(
                            sibling,extra_out,extra_root,project,
                            rffmpeg,rffprobe,stop,progress,
                            replay_bundle=(key=="replayonly"))
                        phase[key+"_render_seconds"]=round(
                            time.monotonic()-_t0,3)
                        extras[key]=extra
                        result[key+"_output"]=extra["output"]
                        result[key+"_manifest"]=extra["manifest"]
                        result[key+"_qa"]=extra["qa"]
                    except Exception as exc:
                        result[key+"_error"]=str(exc)
                        if extra_root is not None \
                                and extra_root.exists():
                            _hold(extra_root,exc)
                if two_versions:
                    primary_key=("replayonly" if "replayonly" in extras
                                 else "multiangle"
                                 if "multiangle" in extras else None)
                    if primary_key is None:
                        raise PlanError(
                            "前回の複数視点版・リプレイのみ版を"
                            "再利用できませんでした")
                    # Primary output/manifest/qa point at the
                    # replayonly version (multiangle if that is
                    # the only one remade); plain <stem>.mp4 is
                    # not produced.
                    result={**extras[primary_key],**result}
                    produced=[k for k in ("multiangle","replayonly")
                              if k in extras]
                    result["primary_version"]=primary_key
                    result["normal_output"]=None
                    result["versions"]=_versions_diag(
                        version_mode,primary_key,produced)
                else:
                    result["primary_version"]=(
                        "replayonly" if replay_only else "normal")
                    result["normal_output"]=result.get("output")
                    result["versions"]=_versions_diag(
                        version_mode,result["primary_version"],
                        [result["primary_version"]]
                        +[k for k in ("multiangle","replayonly")
                          if k in extras])
                phase["total_seconds"]=round(
                    time.monotonic()-_produce_t0,3)
                result["phase_seconds"]=dict(phase)
                result["callout"]=_callout_diag()
                summary=_phase_summary(phase)
                if summary:
                    progress(summary)
                return result
            except Exception as exc:
                if str(exc)=="CANCELLED_NO_RETRY":
                    raise
                progress("前回の映像を再利用できなかったため、"
                         f"通常制作に切り替えます（{exc}）")
                for r in (root,multi_root,replay_root):
                    if r is not None and r.exists():
                        shutil.rmtree(r,ignore_errors=True)
        # fix59 C: root (<stem>.autocine) stays the filming /
        # evidence workspace even in two-version mode; only the
        # plain <stem>.mp4 and its manifest are not produced.
        root.mkdir()
        if shorts_root is not None and not two_versions:
            shorts_root.mkdir()
        # Roots that finished _finish() (a valid output exists): a
        # later aspect failure must NOT _hold() them. See the except
        # handler below.
        finished=set()
        try:
            _stop(stop)
            progress("素材の原本とツールを確認中")
            _fingerprint_t0=time.monotonic()
            if not project.get("events_json") and not recording_only:
                if opts is None:raise PlanError("イベントJSONまたは本人確認したROFLイベント取得が必要")
                preexisting=_fingerprints(project,require_events=False)
                # Deposit the generated source evidence in this immutable bundle.
                events_path=root/"source-events.json"
                _t0=time.monotonic()
                collect_event_export(project,opts,events_path,stop=stop,progress=progress)
                phase["scan_seconds"]=round(time.monotonic()-_t0,3)
                project["events_json"]=str(events_path.resolve())
                assets=_fingerprints(project)
                if not _same({k:v for k,v in assets.items() if k!="events_json"},preexisting):
                    raise PlanError("イベント取得中に原本が変化")
            elif opts is not None and opts["scope"]=="scan":
                raise PlanError("イベント取得のみモードではイベントJSON欄を空にしてください")
            else:
                assets=_fingerprints(project)
            # Fingerprint time excluding the scan itself
            # (scan_seconds is recorded separately above).
            phase["fingerprint_seconds"]=round(
                time.monotonic()-_fingerprint_t0
                -(phase.get("scan_seconds") or 0),3)
            _t0=time.monotonic()
            source,music,plan,ffmpeg,ffprobe,start=prepare(project,ffmpeg,ffprobe,progress,
                                                      exclude_event_ids=exclude_event_ids)
            phase["prepare_seconds"]=round(time.monotonic()-_t0,3)
            # fix78: surface prepare()'s sub-phase timing (music
            # section / beat analysis) in the phase summary.
            for _key in ("music_section_seconds",
                         "music_analysis_seconds",
                         "music_analysis_cache_hit"):
                if _key in (plan.get("prepare_phase_seconds") or {}):
                    phase[_key]=plan["prepare_phase_seconds"][_key]
            # Music scope (Aimin): the whole track never has to be
            # used -- assemble() trims the music to the video length.
            # When the music ends first, the video ends there too:
            # shots that would run past the music end are dropped
            # (recorded in plan["truncation"]) instead of stopping.
            music_available=media.duration(media.probe(music,ffprobe),"audio")-start
            section=(plan.get("music_section") or {}).get("duration")
            if isinstance(section,(int,float)) and section>0:
                # The selected section is the music budget: when it
                # ends, the video ends (the rest of the track is
                # never used just to fill the plan).
                music_available=min(music_available,float(section))
            music_frames=int(music_available*FPS+1e-6)
            if plan["duration_frames"]>music_frames:
                keep=sum(1 for s in plan["shots"]
                         if s["output_end"]<=music_frames)
                if keep==0:
                    raise PlanError(
                        "楽曲が短すぎて、最初のショットまで届きません"
                        f"（使える楽曲{music_available:.1f}秒／"
                        f"最初のショット{plan['shots'][0]['output_end']/FPS:.1f}秒）。"
                        "楽曲区間を長くするか、別の楽曲を選んでください")
                dropped=truncate_plan(plan,keep,{
                    "kind":"music_end",
                    "failed_shot_id":plan["shots"][keep]["shot_id"]
                        if keep<len(plan["shots"]) else None,
                    "failed_shot_number":keep+1,
                    "reason":f"楽曲が{keep}ショット目の終わりで"
                             "終わるため、そこで動画も終わりにします"})
                progress(
                    f"楽曲が終わるため、{keep}ショット目までで"
                    "終わりにして書き出します"
                    f"（残り{len(dropped)}ショットは切り捨てました）")
                if plan["truncation"]["events"][-1].get(
                        "all_kill_scenes_dropped"):
                    progress(ALL_KILL_SCENES_DROPPED_WARNING)
            # fix26-10: check the disk BEFORE any 3D filming, with
            # the plan's real length and aspect count.
            # fix59 C: count only bundles actually rendered --
            # two-version mode renders no normal/shorts bundle.
            ensure_disk_space(out.parent,estimate_production_bytes(
                plan["duration_frames"],
                aspects=max(1,(0 if two_versions
                               else len(_aspects_for_mode(mode)))
                        +(1 if multi_root is not None else 0)
                        +(1 if replay_root is not None else 0)),
                capture=opts is not None))
            engine=_engine(ffmpeg,ffprobe)
            # NVENC: resolve the encoder before any 3D filming. An
            # explicit "nvenc" policy raises PlanError here when NVENC
            # is unavailable (fail before filming, not after). The
            # resolved encoder is recorded in the engine so the manifest
            # shows what was used; _key() hashes this engine, so the
            # encoder becomes part of the cache key consistently.
            # The probe reason is free text and is NOT put in the
            # engine (it would make cache keys unstable); it is
            # recorded in qa by _render_bundle instead.
            encoder,probe_reason=_resolve_production_encoder(project,ffmpeg)
            engine["encoder_policy"]=project.get("encoder_policy","auto")
            engine["encoder"]=encoder
            _plan_check(plan,source,music,start,ffprobe)
            _stop(stop)
            _direction_t0=time.monotonic()
            progress("演出を設計中")
            _prefs=project.get("preferences") or {}
            _scope=_prefs.get("scene_scope") or (
                "kill_assist" if _prefs.get("include_assists")
                else "kill")
            progress({
                "auto":"場面の選び方：おまかせ（キル優先、25〜30秒に"
                       "足りなければアシスト場面を追加します）",
                "kill_assist":"アシスト場面も含めて制作します",
                }.get(_scope,
                      "キルシーンのみで制作します"
                      "（アシスト場面は含めません）"))
            style,direction=choose_direction(instruction,preset,model=None if effects_auto else model,
               summary={"shots":len(plan["shots"]),"duration_frames":plan["duration_frames"],
                        "bpm":plan["music_analysis"].get("bpm"),
                        "reference_median_cut_interval":plan["reference_analysis"].get("median_candidate_interval"),
                        "reference_motion_proxy":plan["reference_analysis"].get("median_motion_proxy"),
                        "reference_saturation_proxy":plan["reference_analysis"].get("mean_saturation_proxy"),
                        "event_counts":[len(s["events"]) for s in plan["shots"]]})
            # Effects (section 07): user-selected effects travel as
            # part of the style dict (design section 3.4), never as a
            # project key -- _snapshot() already passes styles through
            # and _key() hashes the style, so cache separation is
            # automatic. with_effects() is a no-op when nothing was
            # selected, so the manual default output is unchanged.
            # Step 4 おまかせ: per-shot effects from the plan's
            # structured auto_judgment (same calculation as preview).
            _annotate_aa_intervals(plan)
            styles,judgment=styles_for_plan(
                plan,style,effects=effects,callout=callout,
                effects_auto=effects_auto,
                presentation_model=model if effects_auto else None)
            # fix59 B: strip any kill-callout marker the auto
            # judgment may still carry; it is never drawn.
            styles=_strip_callout_styles(styles)
            style=_strip_callout_style(with_effects(
                style,None if effects_auto else effects,callout))
            plan["callout"]=_callout_diag()
            plan["versions"]=_versions_diag(
                version_mode,
                "replayonly" if two_versions or replay_only
                else "normal",[])
            if effects_auto:
                progress(auto_judgment_summary(judgment))
                # fix84: always say whether the local AI ran.
                # The 2026-12-15 18:03 log had no AI line at
                # all (no model selected), so it was impossible
                # to tell AI judgment from rule judgment.
                _ai=(judgment or {}).get("ollama_presentation") or {}
                if model and _ai.get("status")=="USED":
                    progress("ローカルAI演出判断："
                             f"{model} を使用しました")
                elif model:
                    progress("ローカルAI演出判断："
                             f"{model} を使えなかったためルール判断で"
                             f"制作します（{_ai.get('status','不明')}）")
                else:
                    progress("ローカルAI演出判断：モデル未選択のため"
                             "ルール判断で制作します"
                             "（AI演出で qwen3-janetto-text-v2:latest を選ぶと"
                             "ローカルAIが演出とカメラを決めます）")
            elif model:
                progress("ローカルAI演出判断：エフェクトおまかせ"
                         "ではないため使わず、ルール判断で制作します")
            phase["direction_seconds"]=round(
                time.monotonic()-_direction_t0,3)
            _stop(stop)
            # One scan, every camera (Aimin 2026-12-12): when the
            # multi-angle version is wanted, normal and direction
            # takes film in a single session (one same-match scan,
            # one HUD hide/restore, trajectory sampled once per
            # shot); the video is made after all takes.  Direction
            # failures are tolerant inside the session, so an
            # exception here is a normal-take/session failure and
            # propagates exactly as capture_shots did.
            extra=None;replay_extra=None
            _capture_t0=time.monotonic()
            if opts and ((multi_enabled and multi_root is not None)
                         or replay_root is not None):
                unified=capture_shots_with_multiangle(
                    project,plan,opts,root,ffmpeg,ffprobe,
                    stop=stop,progress=progress,
                    multiangle=bool(multi_enabled
                                    and multi_root is not None),
                    replayonly=replay_root is not None,
                    hp_bars=project.get("hp_bars",False))
                raw=unified["normal"]
                extra=unified.get("multiangle")
                replay_extra=unified.get("replayonly")
            elif opts:
                raw=capture_shots(project,plan,opts,root,ffmpeg,ffprobe,stop=stop,progress=progress,hp_bars=project.get("hp_bars",False))
            else:
                raw={}
            if opts:
                # fix59 D3: record/convert/verify happen inside
                # the capture session (other modules); from the
                # production side only their total is measurable.
                phase["capture_seconds"]=round(
                    time.monotonic()-_capture_t0,3)
                phase["capture_breakdown"]=(
                    "record+convert+verify combined; per-phase "
                    "split is inside the capture session")
                # fix63 take-merging evidence: how many takes
                # the session actually filmed (14 -> 10 goal
                # for 4 shots once the normal take is shared).
                phase["capture_normal_takes"]=len(raw or {})
                phase["capture_extra_takes"]=sum(
                    len(v or []) for v in
                    ((extra or {}).get("takes") or {}).values())
                # Shared normal takes ride in "takes" too
                # (same files as the normal record); only a
                # take with its own files was actually filmed
                # as a dedicated replay-only take.
                phase["capture_replayonly_dedicated_takes"]=sum(
                    1 for _sid,_take in
                    ((replay_extra or {}).get("takes")
                     or {}).items()
                    if not (isinstance(_take,dict)
                            and isinstance((raw or {}).get(_sid),dict)
                            and _take.get("video")
                            ==(raw or {})[_sid].get("video")
                            and _take.get("audio")
                            ==(raw or {})[_sid].get("audio")))
                phase["capture_replayonly_shared_takes"]=(
                    len((replay_extra or {}).get("takes") or {})
                    -phase["capture_replayonly_dedicated_takes"])
            captures=_capture_record(root,raw)
            # Filming truncation (clip ran out / shot failed): the
            # plan tail was dropped inside capture_shots, so the
            # per-shot styles computed before filming are trimmed to
            # the surviving shots.  The music is trimmed to the new
            # video length by assemble() (atrim), never stretched.
            if set(styles)!={s["shot_id"] for s in plan["shots"]}:
                styles={s["shot_id"]:styles[s["shot_id"]]
                        for s in plan["shots"]}
            # fix73: QA-degraded shots (soft camera QA /
            # dedup-judged takes) keep their footage with
            # weaker presentation instead of being dropped.
            styles,_weakened=weaken_degraded_styles(styles,raw)
            if _weakened:
                progress("QA degradedショットは弱い演出で"
                         "残します："+", ".join(_weakened))
                plan["degraded_shots"]=_weakened
            # fix78: re-check length vs music after capture
            # truncation (1541: 26.2s plan -> 16.2s shipped
            # against a 27s section with no explicit warning).
            _section_seconds=(plan.get("music_section") or {}).get(
                "duration")
            if isinstance(_section_seconds,(int,float)) \
                    and _section_seconds>0:
                _mismatch=duration_mismatch(
                    plan,float(_section_seconds))
                plan["duration_mismatch"]=_mismatch
                if _mismatch["warning"]:
                    progress(_mismatch["warning"])
            # Multi-angle direction takes were filmed in the same
            # session as the normal takes above; composite them
            # per shot now.  Every failure here is recorded in
            # plan["multiangle"] and logged; the normal version
            # below renders regardless.
            multi_captures=None;multi_diag=None
            if not multi_enabled:
                multi_diag={"enabled":False,"status":"disabled",
                            "shots":{},"failures":[]}
            elif not captures:
                multi_diag={"enabled":True,
                            "status":"skipped_no_capture",
                            "reason":"3D撮影がないため複数視点版は作りません",
                            "shots":{},"failures":[]}
            elif multi_root is None:
                multi_diag={"enabled":True,
                            "status":"skipped_output_path",
                            "reason":multi_path_error
                                or "複数視点版の出力先が使えません",
                            "shots":{},"failures":[]}
            else:
                if extra is None:
                    extra={"takes":{},"shots":{},"failures":[]}
                try:
                    _t0=time.monotonic()
                    multi_captures,multi_diag=_multiangle_composites(
                        root,multi_root,plan,captures,extra,ffmpeg,
                        progress,
                        recording_available={
                            s["shot_id"]:
                                _recording_source(project,s)[1]
                            for s in plan["shots"]})
                    phase["multiangle_composite_seconds"]=round(
                        time.monotonic()-_t0,3)
                except Exception as exc:
                    if str(exc)=="CANCELLED_NO_RETRY" or (
                            stop is not None and stop.is_set()):
                        raise
                    multi_captures=None
                    multi_diag={"enabled":True,
                                "status":"composite_failed",
                                "reason":str(exc)
                                    or exc.__class__.__name__,
                                "shots":{},
                                "failures":list(extra.get("failures")
                                                or [])}
                    progress("複数視点：合成に失敗したため複数視点版は"
                             f"作りません（{exc}）")
            plan["multiangle"]=multi_diag
            # Replay-only version: assemble its capture records
            # from the normal takes + the dedicated takes filmed
            # in the same session.  Failures are recorded in
            # plan["replayonly"]; the normal version renders
            # regardless.
            replay_captures=None;replay_diag=None
            if not replay_enabled:
                replay_diag={"enabled":False,"status":"disabled",
                             "shots":{},"failures":[]}
            elif replay_only:
                replay_diag={"enabled":True,
                             "status":"skipped_already_replay_only",
                             "reason":"主出力自体がリプレイのみ版のため"
                                      "別版は作りません",
                             "shots":{},"failures":[]}
            elif replay_root is None:
                replay_diag={"enabled":True,
                             "status":("skipped_no_capture"
                                       if opts is None
                                       or opts["scope"]=="scan"
                                       else "skipped_output_path"),
                             "reason":replay_path_error
                                 or "3D撮影がないためリプレイのみ版は"
                                    "作りません",
                             "shots":{},"failures":[]}
            else:
                try:
                    _t0=time.monotonic()
                    replay_captures,replay_diag=_replayonly_captures(
                        root,replay_root,plan,captures,
                        replay_extra,progress)
                    phase["replayonly_prepare_seconds"]=round(
                        time.monotonic()-_t0,3)
                except Exception as exc:
                    if str(exc)=="CANCELLED_NO_RETRY" or (
                            stop is not None and stop.is_set()):
                        raise
                    replay_captures=None
                    replay_diag={"enabled":True,
                                 "status":"composite_failed",
                                 "reason":str(exc)
                                     or exc.__class__.__name__,
                                 "shots":{},
                                 "failures":list(
                                     (replay_extra or {})
                                     .get("failures") or [])}
                    progress("リプレイのみ版：準備に失敗したため"
                             "リプレイのみ版は作りません"
                             f"（{exc}）")
            plan["replayonly"]=replay_diag
            # "both": the filmed takes live in the horizontal root;
            # copy them into the vertical root so the vertical bundle
            # renders from its own root (each bundle is self-contained,
            # like revise()). The copy is verified against the
            # recorded file info, like a parent reuse.
            shorts_captures={}
            if mode=="both" and not two_versions:
                for sid,record in captures.items():
                    _copy_verified(root/record["video"],shorts_root/record["video"],record["video_info"])
                    _copy_verified(root/record["audio"],shorts_root/record["audio"],record["audio_info"])
                    shorts_captures[sid]=copy.deepcopy(record)
            plan["scope"]="REPLAY_ONLY_CAPTURE" if replay_only else ("HYBRID_CAPTURE_CANDIDATE" if captures else "RECORDING_PRODUCTION")
            # Per-aspect render (design section 4.2): each aspect gets
            # its own root, manifest and finish, so a vertical failure
            # never marks a finished horizontal output as HOLD (and
            # vice versa). The plan, styles, engine and captures are
            # shared (the plan is aspect-independent by design); the
            # aspect itself travels as a transient project key
            # "_render_aspect" (never persisted in the manifest
            # project). Vertical-only writes the vertical file to the
            # user-chosen output path; "both" writes horizontal to
            # the chosen path and vertical to <stem>_shorts.mp4.
            results={}
            aspects=_aspects_for_mode(mode)
            if two_versions:
                # fix59 C: the normal mixed bundle (and its
                # Shorts variant) is not rendered at all; the
                # plain <stem>.mp4 is not produced.  Primary
                # output points at replayonly below.
                progress("通常の混合版は作りません。複数視点版と"
                         "リプレイのみ版の2本だけ制作します"
                         "（主出力はリプレイのみ版です）")
                if mode=="both":
                    progress("縦版（Shorts）の通常版も作りません。"
                             "2本とも横向きで制作します")
                aspects=[]
            _normal_t0=time.monotonic()
            for aspect_index,aspect in enumerate(aspects):
                if aspect==ASPECT_HORIZONTAL:
                    aroot,aout,acaptures=root,out,captures
                elif mode=="both":
                    aroot,aout,acaptures=shorts_root,shorts_out,shorts_captures
                else:  # vertical only: the chosen output IS vertical
                    aroot,aout,acaptures=root,out,captures
                vproject=dict(project);vproject["_render_aspect"]=aspect
                vproject["_video_critic"]=bool(effects_auto and model)
                bundle_progress=(_scaled_progress(progress,50*aspect_index,50)
                                 if len(aspects)>1 else progress)
                rows,candidate,qa=_render_bundle(aroot,vproject,plan,styles,acaptures,assets,engine,ffmpeg,ffprobe,start,stop,bundle_progress)
                manifest={"schema":SCHEMA,"status":"PASS_LOCAL_MEDIA_CANDIDATE","project":project,"assets":assets,"engine":engine,
                          "plan":plan,"styles":styles,"segments":rows,"captures":acaptures,"music_start":start,
                          "direction":{"requested":style,"instruction":instruction,"preset":preset,
                                       "effects_mode":"auto" if effects_auto else "manual",**direction},"qa":qa,"parent":None,
                          "windows_replay_capture":"MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN" if acaptures else "NOT_RUN",
                          "formal_montage_acceptance":False}
                results[aspect]=_finish(aroot,aout,candidate,manifest,assets,stop,ffmpeg=ffmpeg)
                finished.add(aroot)
            if two_versions:
                base=None
            elif mode=="both":
                phase["normal_render_seconds"]=round(
                    time.monotonic()-_normal_t0,3)
                # Horizontal result shape is unchanged; the vertical
                # result is added under "shorts_*" keys.
                primary=results[ASPECT_HORIZONTAL]
                vertical=results[ASPECT_VERTICAL]
                base={**primary,
                      "shorts_output":vertical["output"],
                      "shorts_manifest":vertical["manifest"],
                      "shorts_qa":vertical["qa"]}
            else:
                phase["normal_render_seconds"]=round(
                    time.monotonic()-_normal_t0,3)
                base=results[aspects[0]]
            # Multi-angle version last, in its own root/output:
            # its failure is logged and reported, never fatal to
            # the finished normal version.
            multi_result=None;multi_error=None
            if multi_captures:
                try:
                    progress("複数視点版を制作中")
                    _t0=time.monotonic()
                    maspect=(ASPECT_VERTICAL if mode=="vertical"
                             else ASPECT_HORIZONTAL)
                    vproject=dict(project)
                    vproject["_video_critic"]=bool(effects_auto and model)
                    vproject["_render_aspect"]=maspect
                    rows,candidate,qa=_render_bundle(
                        multi_root,vproject,plan,styles,
                        multi_captures,assets,engine,ffmpeg,ffprobe,
                        start,stop,progress)
                    phase["multiangle_render_seconds"]=round(
                        time.monotonic()-_t0,3)
                    plan["phase_seconds"]=dict(phase)
                    qa=dict(qa);qa["multiangle"]={
                        "status":multi_diag.get("status"),
                        "structure":multi_diag.get("structure"),
                        "base":multi_diag.get("base"),
                        "recording_contrast_shots":
                            multi_diag.get(
                                "recording_contrast_shots"),
                        "all_3d_fallback_shots":
                            multi_diag.get(
                                "all_3d_fallback_shots"),
                        "composited_shots":multi_diag.get(
                            "composited_shots")}
                    qa["versions"]=_versions_diag(
                        version_mode,
                        "replayonly" if two_versions else "normal",
                        ["multiangle"])
                    qa["phase_seconds"]={
                        **phase,**(qa.get("phase_seconds") or {})}
                    manifest={"schema":SCHEMA,
                              "status":"PASS_LOCAL_MEDIA_CANDIDATE",
                              "project":project,"assets":assets,
                              "engine":engine,"plan":plan,
                              "styles":styles,"segments":rows,
                              "captures":multi_captures,
                              "music_start":start,
                              "direction":{"requested":style,
                                           "instruction":instruction,
                                           "preset":preset,
                                           "effects_mode":"auto"
                                               if effects_auto
                                               else "manual",
                                           **direction},
                              "qa":qa,"parent":None,
                              "multiangle":multi_diag,
                              "windows_replay_capture":
                                  "MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN",
                              "formal_montage_acceptance":False}
                    _t0=time.monotonic()
                    multi_result=_finish(multi_root,multi_out,
                                         candidate,manifest,assets,
                                         stop,ffmpeg=ffmpeg)
                    phase["multiangle_finish_seconds"]=round(
                        time.monotonic()-_t0,3)
                    finished.add(multi_root)
                    if two_versions:
                        finished.add(root)
                    progress("複数視点版が完成しました: "
                             +multi_result["output"])
                except Exception as exc:
                    multi_error=str(exc) or exc.__class__.__name__
                    _hold(multi_root,exc)
                    progress("複数視点版は作れませんでした"
                             f"（理由：{multi_error}）")
            elif multi_enabled and multi_diag is not None and (
                    two_versions or multi_diag.get("status") not in (
                        "skipped_no_capture",)):
                multi_error=(multi_diag.get("reason")
                             or multi_diag.get("status"))
            # Replay-only version last, in its own root/output:
            # its failure is logged and reported, never fatal
            # to the finished normal version.
            replay_result=None;replay_error=None
            if replay_captures:
                try:
                    progress("リプレイのみ版を制作中")
                    _t0=time.monotonic()
                    raspect=(ASPECT_VERTICAL if mode=="vertical"
                             else ASPECT_HORIZONTAL)
                    vproject=dict(project)
                    vproject["_video_critic"]=bool(effects_auto and model)
                    vproject["_render_aspect"]=raspect
                    vproject["_replayonly_bundle"]=True
                    replay_styles=_replayonly_styles(styles)
                    replay_plan=_replayonly_plan(plan,replay_diag)
                    replay_styles={sid:replay_styles[sid]
                                   for sid in replay_captures}
                    rows,candidate,qa=_render_bundle(
                        replay_root,vproject,replay_plan,replay_styles,
                        replay_captures,assets,engine,ffmpeg,
                        ffprobe,start,stop,progress)
                    phase["replayonly_render_seconds"]=round(
                        time.monotonic()-_t0,3)
                    plan["phase_seconds"]=dict(phase)
                    qa=dict(qa);qa["replayonly"]={
                        "status":replay_diag.get("status"),
                        "filmed_shots":replay_diag.get(
                            "filmed_shots"),
                        "recording_fallback_shots":[],
                        "excluded_shots":replay_diag.get(
                            "excluded_shots")}
                    qa["versions"]=_versions_diag(
                        version_mode,"replayonly",["replayonly"])
                    qa["phase_seconds"]={
                        **phase,**(qa.get("phase_seconds") or {})}
                    manifest={"schema":SCHEMA,
                              "status":"PASS_LOCAL_MEDIA_CANDIDATE",
                              "project":project,"assets":assets,
                              "engine":engine,"plan":plan,
                              "styles":replay_styles,"segments":rows,
                              "captures":replay_captures,
                              "music_start":start,
                              "direction":{"requested":style,
                                           "instruction":instruction,
                                           "preset":preset,
                                           "effects_mode":"auto"
                                               if effects_auto
                                               else "manual",
                                           **direction},
                              "qa":qa,"parent":None,
                              "replayonly":replay_diag,
                              "windows_replay_capture":
                                  "MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN",
                              "formal_montage_acceptance":False}
                    _t0=time.monotonic()
                    replay_result=_finish(replay_root,replay_out,
                                          candidate,manifest,assets,
                                          stop,ffmpeg=ffmpeg)
                    phase["replayonly_finish_seconds"]=round(
                        time.monotonic()-_t0,3)
                    finished.add(replay_root)
                    if two_versions:
                        finished.add(root)
                    progress("リプレイのみ版が完成しました: "
                             +replay_result["output"])
                except Exception as exc:
                    replay_error=str(exc) or exc.__class__.__name__
                    _hold(replay_root,exc)
                    progress("リプレイのみ版は作れませんでした"
                             f"（理由：{replay_error}）")
            elif replay_enabled and replay_diag is not None and (
                    two_versions or replay_diag.get("status") not in (
                        "skipped_no_capture",
                        "skipped_already_replay_only")):
                replay_error=(replay_diag.get("reason")
                              or replay_diag.get("status"))
            produced=[]
            if base is not None:
                produced.append("replayonly" if replay_only
                                else "normal")
            if multi_result:
                produced.append("multiangle")
            if replay_result:
                produced.append("replayonly")
            if two_versions:
                # Primary = replayonly, else multiangle.  Both
                # failing is a production failure: no normal
                # mixed fallback exists any more.
                if replay_result:
                    base=replay_result;primary_version="replayonly"
                elif multi_result:
                    base=multi_result;primary_version="multiangle"
                    progress("リプレイのみ版が作れなかったため、"
                             "複数視点版を主出力にします")
                else:
                    raise PlanError(
                        "複数視点版もリプレイのみ版も作れませんでした。"
                        "通常の混合版は廃止したため、代わりの動画は"
                        f"出しません（複数視点版：{multi_error}／"
                        f"リプレイのみ版：{replay_error}）")
                base={**base,"shorts_output":None,
                      "shorts_manifest":None,"shorts_qa":None}
            elif replay_only:
                primary_version="replayonly"
            else:
                primary_version="normal"
            phase["total_seconds"]=round(
                time.monotonic()-_produce_t0,3)
            versions=_versions_diag(version_mode,primary_version,
                                    produced)
            plan["versions"]=versions
            plan["phase_seconds"]=dict(phase)
            if two_versions:
                # Diagnostics in the filming workspace root, so
                # the missing plain <stem>.mp4 is explained where
                # a reader would look for its manifest.
                try:
                    _json_write(root/"versions.json",{
                        **versions,
                        "primary_output":base["output"],
                        "multiangle_output":(multi_result or {})
                            .get("output"),
                        "replayonly_output":(replay_result or {})
                            .get("output"),
                        "multiangle_error":multi_error,
                        "replayonly_error":replay_error,
                        "phase_seconds":dict(phase)})
                except (OSError,ValueError):
                    pass
            summary=_phase_summary(phase)
            if summary:
                progress(summary)
            return {**base,
                    "multiangle_output":(multi_result or {}).get("output"),
                    "multiangle_manifest":(multi_result or {}).get("manifest"),
                    "multiangle_qa":(multi_result or {}).get("qa"),
                    "multiangle_error":multi_error,
                    "replayonly_output":(replay_result or {}).get("output"),
                    "replayonly_manifest":(replay_result or {}).get("manifest"),
                    "replayonly_qa":(replay_result or {}).get("qa"),
                    "replayonly_error":replay_error,
                    "primary_version":primary_version,
                    "normal_output":(None if two_versions
                                     else base.get("output")),
                    "versions":versions,
                    "phase_seconds":dict(phase),
                    "callout":_callout_diag()}
        except Exception as exc:
            # A root that finished _finish() keeps its valid output:
            # only the unfinished roots are held (a shared-work
            # failure holds both roots; a vertical failure after a
            # finished horizontal holds only the vertical root).
            for r in (root,shorts_root,multi_root,replay_root):
                if r is not None and r not in finished:
                    _hold(r,exc)
            raise


def _load_parent(path,ffmpeg,ffprobe,*,music_only_new_music=None):
    p=media.local_file(path,{".json"});root=p.parent
    if p.name!="manifest.json" or (root/"hold.json").exists():raise PlanError("成功した制作履歴を指定してください")
    m=_json_read(p);complete=_json_read(root/"complete.json")
    if (m.get("schema")!=SCHEMA or m.get("status")!="PASS_LOCAL_MEDIA_CANDIDATE" or
            complete.get("schema")!=SCHEMA or complete.get("manifest_sha256")!=_sha(p) or
            complete.get("output_sha256")!=m["output"]["sha256"]):
        raise PlanError("完成履歴の証拠が不足")
    if music_only_new_music is not None:
        # fix45 music-only remake: the previous MP4 may have been
        # moved/deleted and the old track/events file replaced;
        # neither is reused, so neither is required.  Everything
        # actually reused (recording/clips/replay fingerprints,
        # segment + capture hashes below, engine identity) still
        # verifies exactly as before.
        old_project={k:v for k,v in m["project"].items()
                     if k not in ("music","events_json")}
        old_assets={k:v for k,v in m["assets"].items()
                    if k not in ("music","events_json")}
        # _fingerprints requires a music entry; give it the new
        # track and drop that entry before comparing.
        old_project["music"]=music_only_new_music
        checked={k:v for k,v in _fingerprints(
            old_project,require_events=False).items()
            if k!="music"}
        if (not _same(checked,old_assets) or
                not _same(_engine_for_compare(_engine(ffmpeg,ffprobe)),
                          _engine_for_compare(m["engine"]))):
            raise PlanError("旧素材・レンダラーの同一性HOLD")
    elif (not _same(_file_info(m["output"]["path"]),{k:m["output"][k] for k in ("bytes","sha256")}) or
            not _same(_fingerprints(m["project"]),m["assets"]) or
            not _same(_engine_for_compare(_engine(ffmpeg,ffprobe)),_engine_for_compare(m["engine"]))):
        raise PlanError("旧出力・素材・レンダラーの同一性HOLD")
    plan=m["plan"]
    if music_only_new_music is not None:
        # Validate the plan against the NEW track (the old one may
        # be gone); start clamped the same way _remake_bundle does.
        new_duration=media.duration(
            media.probe(music_only_new_music,ffprobe),"audio")
        start=min(float(m.get("music_start") or 0.0),
                  max(0.0,new_duration-plan["duration_frames"]/FPS))
        shots=_plan_check(plan,m["project"].get("recording"),
                          music_only_new_music,start,ffprobe)
    else:
        shots=_plan_check(plan,m["project"].get("recording"),m["project"]["music"],m["music_start"],ffprobe)
    ids=[s["shot_id"] for s in shots]
    _verify_capture_entries(root,m["captures"],ids)
    rows=m["segments"]
    if len(rows)!=len(shots) or set(m["styles"])!=set(ids):raise PlanError("旧区間の対応不一致")
    for i,(shot,row) in enumerate(zip(shots,rows)):
        sid=shot["shot_id"];name=f"segment-{i:04d}.mov"
        if (row["shot_id"]!=sid or row["filename"]!=name or
            row["cache_key"]!=_key(shot,validate_style(m["styles"][sid]),m["captures"].get(sid),m["assets"],m["engine"]) or
            not _same(_file_info(root/name),row["file"])):
            raise PlanError("旧区間cache hash不一致")
    return p,root,m


def _parent_prefer_nvenc_hint(manifest_path):
    """False only when the parent manifest says encoder_policy=cpu.

    A hint for media.tools() before _load_parent() validates the
    manifest: unreadable/invalid manifests keep the default
    (True) and fail later in _load_parent exactly as before.
    CPU-policy revisions then never NVENC-probe (fix36-E)."""
    try:
        parent=_json_read(media.local_file(manifest_path,{".json"}))
        project=parent.get("project") or {}
        return project.get("encoder_policy","auto")!="cpu"
    except Exception:
        return True


def revise(manifest_path,output,begin,end,ffmpeg=None,ffprobe=None,*,instruction="",preset="auto",
           camera_factor=None,capture=None,effects=None,callout=False,effects_auto=None,stop=None,progress=lambda s:None):
    """Whole intersecting shots only, cached bytes for every unchanged shot.
    Recapture is an explicit new operation, never inherited from history.
    """
    if manifest_path is None or (isinstance(manifest_path,str)
                                 and not manifest_path.strip()):
        raise PlanError("制作履歴が指定されていません")
    if not isinstance(instruction,str) or not isinstance(preset,str) \
            or not preset.strip():
        raise PlanError("修正の指示が不正です")
    if camera_factor is not None:
        number(camera_factor,"camera factor")
    if effects is not None and not isinstance(effects,dict):
        raise PlanError("エフェクト指定が不正です")
    opts=validate_capture_options(capture)
    if opts is not None and opts["scope"]!="changed":raise PlanError("部分撮影はchangedのみ")
    if camera_factor is not None and opts is None:raise PlanError("カメラ変更には実機再撮影の新規確認が必要")
    out,root=_output_paths(output)
    with production_lock():
        ffmpeg,ffprobe=media.tools(
            ffmpeg,ffprobe,
            prefer_nvenc=_parent_prefer_nvenc_hint(manifest_path))
        p,old_root,old=_load_parent(manifest_path,ffmpeg,ffprobe)
        parent_sha=_sha(p)
        if opts is not None and (
                old["project"].get("input_mode")=="recording_only"
                or old["project"].get("sync_method")=="DOR_JSON"):
            # Recapture in a revision must not bypass the dor-only
            # filming ban / combined verification (step 5).  A
            # combined parent (COMBINED_DOR_JSON) may recapture its
            # changed shots; capture_shots re-scans and match_scan
            # re-verifies against the parent combined export.
            raise PlanError(
                "dor.gg録画だけの制作の部分修正では3D撮影はできません。"
                "両方使う制作で同じ試合の確認を通して作り直してください")
        if begin is None and end is None:
            interval=revision_range(instruction)
            if interval is None:raise PlanError("修正範囲を秒または時刻で明示してください")
            begin,end=interval
        begin,end=number(begin,"revision begin"),number(end,"revision end")
        if camera_factor is None and any(word in instruction for word in ("カメラ","回り込み")):
            if opts is None:raise PlanError("カメラ指示には今回の実機再撮影確認が必要")
            if any(word in instruction for word in ("控え","抑え","減ら")):camera_factor=.65
            elif any(word in instruction for word in ("派手","強","激し")):camera_factor=1.25
            else:raise PlanError("カメラ変更倍率を明示してください")
        original=old["plan"]
        if not 0<=begin<end<=original["duration_frames"]/FPS+.000001:
            raise PlanError("部分修正範囲が不正")
        changed={s["shot_id"] for s in original["shots"] if s["output_start"]/FPS<end and s["output_end"]/FPS>begin}
        if not changed:raise PlanError("部分修正の対象なし")
        if camera_factor is not None:
            plan=revise_plan(original,begin,end,camera_factor=camera_factor)
        else:plan=copy.deepcopy(original)
        anchors=original["capture_handoff"]["sync_anchors"]
        plan["capture_handoff"]=draft_handoff(plan,Sync(**anchors),bool(old["project"].get("replay")))
        style,direction=choose_direction(instruction,preset)
        # Effects are inherited from the parent unless the caller
        # explicitly overrides them: a partial revision reuses
        # unchanged segments byte-identically (their effects are baked
        # in), so changing effects for changed shots only would make
        # the video inconsistent. The GUI does not pass effects here.
        # effects=None inherits; an explicit {} removes them from
        # changed shots. callout=False inherits the parent's value.
        inherited_effects, inherited_callout, inherited_auto = \
            _inherited_effects(old)
        if effects_auto is None:
            effects_auto = inherited_auto and effects is None
        if effects is None and not effects_auto:
            effects = inherited_effects
        # fix59 B: kill text abolished -- never inherited,
        # never requested.
        callout = False
        _annotate_aa_intervals(plan)
        auto_styles,judgment=styles_for_plan(
            plan,style,effects=effects,callout=callout,
            effects_auto=effects_auto)
        style = with_effects(style, None if effects_auto else effects,
                             callout)
        if effects_auto:
            progress(auto_judgment_summary(judgment))
        # Keep the structured auto judgment in step with the
        # revised plan/styles recorded in the new manifest.
        plan["auto_judgment"]=judgment
        plan["callout"]=_callout_diag()
        styles=copy.deepcopy(old["styles"])
        # fix59 B: a parent segment with kill text baked in must
        # not be reused byte-identically; re-render those shots.
        changed |= {sid for sid,st in styles.items()
                    if _style_has_callout(st)}
        for s in plan["shots"]:
            if s["shot_id"] in changed:
                styles[s["shot_id"]]=auto_styles[s["shot_id"]]
        styles=_strip_callout_styles(styles)
        style=_strip_callout_style(style)
        plan["revision"]={"changed_shots":sorted(changed),"requested_seconds":[begin,end],
                          "rendered":True,"parent_manifest_sha256":parent_sha}
        # NVENC: resolve the encoder before creating the output dir.
        # An explicit "nvenc" policy raises PlanError here when NVENC
        # is unavailable. The engine stays old["engine"] (unchanged):
        # _key() hashes it, so changing it would break the parent's
        # cache keys. The encoder used for re-rendered segments is
        # recorded per row.
        _resolve_production_encoder(old["project"],ffmpeg)
        # Shorts: a revision keeps the parent's aspect (a horizontal
        # parent stays horizontal, a vertical parent stays vertical).
        # The aspect travels as a transient project key on a copy, so
        # the revised manifest's project is unchanged (no transient
        # key is persisted).
        aspect=_parent_aspect(old)
        vproject=dict(old["project"]);vproject["_render_aspect"]=aspect
        ensure_disk_space(out.parent,estimate_production_bytes(
            plan["duration_frames"],aspects=1,capture=opts is not None))
        root.mkdir()
        try:
            _stop(stop)
            captures={}
            for sid,record in old["captures"].items():
                if opts is not None and sid in changed:continue
                _copy_verified(old_root/record["video"],root/record["video"],record["video_info"])
                _copy_verified(old_root/record["audio"],root/record["audio"],record["audio_info"])
                captures[sid]=copy.deepcopy(record)
            if opts:
                raw=capture_shots(old["project"],plan,opts,root,ffmpeg,ffprobe,shot_ids=changed,
                                  stop=stop,progress=progress,hp_bars=old["project"].get("hp_bars",False))
                captures.update(_capture_record(root,raw))
            plan["scope"]="REPLAY_ONLY_CAPTURE" if old["project"].get("input_mode")=="replay_only" else ("HYBRID_CAPTURE_CANDIDATE" if captures else "RECORDING_PRODUCTION")
            rows,candidate,qa=_render_bundle(root,vproject,plan,styles,captures,old["assets"],old["engine"],
                                            ffmpeg,ffprobe,old["music_start"],stop,progress,
                                            parent=old,parent_root=old_root,changed=changed)
            # Source revision, prior MP4 and all prior cache entries must stay unchanged.
            _,_,fresh=_load_parent(p,ffmpeg,ffprobe)
            if _sha(p)!=parent_sha or not _same(fresh,old):raise PlanError("旧制作履歴の変更HOLD")
            m={"schema":SCHEMA,"status":"PASS_LOCAL_MEDIA_CANDIDATE","project":old["project"],"assets":old["assets"],
               "engine":old["engine"],"plan":plan,"styles":styles,"segments":rows,
               "captures":captures,"music_start":old["music_start"],"direction":{"requested":style,"instruction":instruction,"preset":preset,"effects_mode":"auto" if effects_auto else "manual",**direction},
               "qa":qa,"parent":{"manifest_sha256":parent_sha,"changed_shots":sorted(changed)},
               "windows_replay_capture":"MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN" if captures else "NOT_RUN",
               "formal_montage_acceptance":False}
            return _finish(root,out,candidate,m,old["assets"],stop,ffmpeg=ffmpeg)
        except Exception as exc:_hold(root,exc);raise


def revise_events(manifest_path,output,ffmpeg=None,ffprobe=None,*,manual_events_json=None,
                  instruction="",preset="auto",effects=None,callout=False,effects_auto=None,stop=None,progress=lambda s:None):
    """Re-plan from the CURRENT manual-events file, then re-render.

    Step 6 (kill-time edit): after the user adds/edits/deletes manual
    kill times in the GUI, the parent manifest's plan is stale. This
    re-runs prepare() with the current manual-events file (the step 5
    merge inside prepare picks the edits up) and builds a new
    create-only production linked to the parent. events_json is never
    rewritten; the parent manifest, its MP4 and its segments are never
    modified (verified again at the end, as in revise()).

    Shot reuse: make_plan() numbers shots positionally, so adding a
    kill can renumber later shots. When the re-planned shot list is
    not longer than the parent's, unchanged shots are reused by
    cache-key hash (the existing _render_bundle parent path); only
    shots whose content changed are re-rendered. A longer shot list
    (kill added) is fully re-rendered, and the change is recorded in
    plan["revision"]. Hash-reuse across a longer shot list is a later
    milestone.

    3D captures: not supported yet. A re-plan can move/renumber shots,
    so old capture footage cannot be remapped to the new shot list
    safely. If the parent has captures, this raises PlanError instead
    of silently misattributing footage. Recording-only productions
    (the current default) are fully supported.
    """
    if manifest_path is None or (isinstance(manifest_path,str)
                                 and not manifest_path.strip()):
        raise PlanError("制作履歴が指定されていません")
    if manual_events_json is not None and (
            not isinstance(manual_events_json,(str,os.PathLike))
            or not str(manual_events_json).strip()):
        raise PlanError("手動イベントファイルが指定されていません")
    if not isinstance(instruction,str) or not isinstance(preset,str) \
            or not preset.strip():
        raise PlanError("修正の指示が不正です")
    out,root=_output_paths(output)
    with production_lock():
        ffmpeg,ffprobe=media.tools(
            ffmpeg,ffprobe,
            prefer_nvenc=_parent_prefer_nvenc_hint(manifest_path))
        p,old_root,old=_load_parent(manifest_path,ffmpeg,ffprobe)
        parent_sha=_sha(p)
        if old.get("captures"):
            # A re-plan can move/renumber shots, so filmed takes
            # (including combined dor+replay productions) cannot be
            # remapped safely: refuse clearly instead of silently
            # dropping or misattributing the 3D footage.
            raise PlanError("3D撮影ありの制作は、手動イベント修正後の再計画に未対応です。"
                "両方使う制作も含め、撮影済み素材を新しいショット一覧へ"
                "対応付けられないためです。手動キルを直した場合は、"
                "通常の制作で作り直してください（同じ試合の確認と"
                "撮影承認は取り直します）")
        project=copy.deepcopy(old["project"])
        mpath=manual_events_json or project.get("manual_events_json")
        if not mpath:
            raise PlanError("手動イベントファイルが指定されていません。"
                "制作時の手動イベントファイルを指定するか、制作し直してください")
        project["manual_events_json"]=str(mpath)
        _stop(stop)
        progress("手動イベントを反映して計画を作り直しています")
        _video,_music,plan,ffmpeg,ffprobe,start=prepare(project,ffmpeg,ffprobe,progress)
        old_shots=old["plan"]["shots"];new_shots=plan["shots"]
        # Positional reuse is safe whenever the re-planned shot list is
        # not longer than the parent's: make_plan() numbers shots
        # positionally (shot-001, shot-002, ...), so new shot i maps to
        # old segment i, and the cache-key comparison below is the real
        # guard -- a shot is reused only when its full content (shot
        # dict + style + capture + assets + engine) hashes identically.
        # A longer shot list (kill added) cannot reuse positionally and
        # is fully re-rendered. structure_changed records whether the
        # shot-id list differs (kill added or deleted), separately from
        # whether reuse applied.
        reusable=len(new_shots)<=len(old_shots)
        structure_changed=([s["shot_id"] for s in new_shots]
                           !=[s["shot_id"] for s in old_shots])
        style,direction=choose_direction(instruction,preset)
        # Effects are inherited from the parent unless the caller
        # explicitly overrides them (same rule as revise()).
        inherited_effects, inherited_callout, inherited_auto = \
            _inherited_effects(old)
        if effects_auto is None:
            effects_auto = inherited_auto and effects is None
        if effects is None and not effects_auto:
            effects = inherited_effects
        # fix59 B: kill text abolished -- never inherited,
        # never requested.
        callout = False
        # The re-planned plan carries a fresh auto_judgment; auto
        # styles are computed for every shot so the cache-key change
        # detection below compares shot + final style, as before.
        _annotate_aa_intervals(plan)
        auto_styles,judgment=styles_for_plan(
            plan,style,effects=effects,callout=callout,
            effects_auto=effects_auto)
        auto_styles=_strip_callout_styles(auto_styles)
        style = _strip_callout_style(with_effects(
            style, None if effects_auto else effects, callout))
        plan["callout"]=_callout_diag()
        if effects_auto:
            progress(auto_judgment_summary(judgment))
        # NVENC: resolve the encoder before creating the output dir
        # (explicit "nvenc" fails loudly here when unavailable). The
        # engine stays old["engine"], as in revise().
        _resolve_production_encoder(project,ffmpeg)
        # Shorts: a revision keeps the parent's aspect (see revise()).
        aspect=_parent_aspect(old)
        vproject=dict(project);vproject["_render_aspect"]=aspect
        ensure_disk_space(out.parent,estimate_production_bytes(
            plan["duration_frames"],aspects=1,capture=False))
        root.mkdir()
        try:
            _stop(stop)
            if reusable:
                # Positional reuse: changed = shots whose cache key differs
                # from the parent segment (computed with the carried-over
                # style, before refreshing styles for changed shots).
                styles=_strip_callout_styles(
                    copy.deepcopy(old["styles"]))
                changed=set()
                for i,shot in enumerate(new_shots):
                    sid=shot["shot_id"]
                    # Manual mode keeps the carried style for the key
                    # check (existing reuse semantics); auto mode
                    # checks the freshly judged style, so a shot
                    # whose judgment changed is re-rendered.
                    check_style=(auto_styles[sid] if effects_auto
                                 else styles[sid])
                    key=_key(shot,check_style,None,old["assets"],old["engine"])
                    if key!=old["segments"][i]["cache_key"]:
                        changed.add(sid)
                for shot in new_shots:
                    if shot["shot_id"] in changed:
                        styles[shot["shot_id"]]=auto_styles[shot["shot_id"]]
                rows,candidate,qa=_render_bundle(root,vproject,plan,styles,{},old["assets"],old["engine"],
                                                ffmpeg,ffprobe,start,stop,progress,
                                                parent=old,parent_root=old_root,changed=changed)
            else:
                # Shot list changed (kill added/deleted): full re-render.
                # Positional segment reuse cannot apply across renumbering.
                styles=auto_styles
                changed={s["shot_id"] for s in new_shots}
                rows,candidate,qa=_render_bundle(root,vproject,plan,styles,{},old["assets"],old["engine"],
                                                ffmpeg,ffprobe,start,stop,progress)
            plan["scope"]="RECORDING_PRODUCTION"
            plan["revision"]={"changed_shots":sorted(changed),"replanned":True,
                "manual_events_applied":plan.get("manual_events_applied",[]),
                "manual_events_dropped":plan.get("manual_events_dropped",[]),
                "structure_changed":structure_changed,"rendered":True,
                "parent_manifest_sha256":parent_sha}
            # Source revision, prior MP4 and all prior cache entries must stay unchanged.
            _,_,fresh=_load_parent(p,ffmpeg,ffprobe)
            if _sha(p)!=parent_sha or not _same(fresh,old):raise PlanError("旧制作履歴の変更HOLD")
            m={"schema":SCHEMA,"status":"PASS_LOCAL_MEDIA_CANDIDATE","project":project,"assets":old["assets"],
               "engine":old["engine"],"plan":plan,"styles":styles,"segments":rows,
               "captures":{},"music_start":start,"direction":{"requested":style,"instruction":instruction,"preset":preset,"effects_mode":"auto" if effects_auto else "manual",**direction},
               "qa":qa,"parent":{"manifest_sha256":parent_sha,"changed_shots":sorted(changed)},
               "windows_replay_capture":"NOT_RUN","formal_montage_acceptance":False}
            return _finish(root,out,candidate,m,old["assets"],stop,ffmpeg=ffmpeg)
        except Exception as exc:_hold(root,exc);raise
