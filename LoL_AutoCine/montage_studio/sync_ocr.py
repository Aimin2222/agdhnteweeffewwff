"""Optional local match-clock OCR; fixed-rate continuous recording only.

No game access, model, download or network. A clock match is not match identity.
"""
from __future__ import annotations

from dataclasses import asdict
import math
from pathlib import Path
import re
import shutil
import subprocess

from . import media
from .planner import Sync, PlanError, number


def clock_seconds(s):
    if not isinstance(s,str) or not re.fullmatch(r"\d{1,3}:[0-5]\d",s):
        return None
    m,sec=map(int,s.split(":"))
    return m*60+sec if m<180 else None


def infer_sync(windows, *, sample_slack=.035, max_uncertainty=.16):
    """Each displayed MM:SS is floor(game time). Intersect offset intervals.

    Every sampled window must agree; never interpolate over a known clock jump.
    The caller still must establish that the video is one continuous match.
    """
    if not isinstance(windows,list) or not 3<=len(windows)<=7:
        raise PlanError("at least three clock windows required")
    lower=-math.inf;upper=math.inf;all_rows=[];previous_end=-1
    for rows in windows:
        if not isinstance(rows,list) or not 6<=len(rows)<=24:
            raise PlanError("insufficient reliable clock readings; use manual anchors")
        times=[];clocks=[];lo=-math.inf;hi=math.inf
        for t,clock in rows:
            t=number(t,"sample PTS")
            if t<0 or type(clock) is not int or not 0<=clock<10800:
                raise PlanError("invalid OCR sample")
            if times and t<=times[-1]:raise PlanError("unordered OCR sample")
            if clocks and clock<clocks[-1]:raise PlanError("clock reverses")
            times.append(t);clocks.append(clock)
            lo=max(lo,clock-t-sample_slack)
            hi=min(hi,clock+1-t+sample_slack)
        if times[0]<=previous_end or times[-1]-times[0]<1.05 or clocks[-1]-clocks[0]<1 or hi<lo:
            raise PlanError("clock paused, skipped, ambiguous or discontinuous")
        previous_end=times[-1]
        lower=max(lower,lo);upper=min(upper,hi)
        all_rows.extend(zip(times,clocks))
    if upper<lower or (upper-lower)/2>max_uncertainty:
        raise PlanError("clock sync uncertainty too high or offset drift; use manual anchors")
    offset=(lower+upper)/2
    v0=max(all_rows[0][0],-offset)
    v1=all_rows[-1][0]
    sync=Sync(v0+offset,v0,v1+offset,v1)
    return sync,{"method":"LOCAL_CLOCK_OCR","status":"ESTIMATED_CONTINUOUS_CLOCK",
                 "offset_seconds":round(offset,6),"uncertainty_seconds":round((upper-lower)/2,6),
                 "window_count":len(windows),"accepted_samples":len(all_rows),
                 "coverage_video_seconds":[v0,v1],"match_identity":"NOT_VERIFIED",
                 "hud_clock_bias":"NOT_CALIBRATED","unsampled_discontinuities":"NOT_VERIFIED",
                 "sync":asdict(sync)}


def _crop(roi,width,height):
    if not isinstance(roi,(list,tuple)) or len(roi)!=4:
        raise PlanError("clock ROI needs [x,y,width,height] normalized to 0–1")
    x,y,w,h=(number(x,"clock ROI") for x in roi)
    if min(x,y)<0 or w<=0 or h<=0 or x+w>1.000001 or y+h>1.000001:
        raise PlanError("clock ROI outside image")
    xx,yy=int(x*width),int(y*height)
    ww,hh=min(width-xx,round(w*width)),min(height-yy,round(h*height))
    if not 16<=ww<=width*.4 or not 8<=hh<=height*.3:
        raise PlanError("clock ROI too small or too large")
    return xx,yy,ww,hh


def _ocr_variant(source,ffmpeg,tesseract,t,crop,filters):
    x,y,w,h=crop
    # Actual frame PTS, not an assumed requested frame. Do not read remote inputs.
    p=media.call([ffmpeg,"-hide_banner","-loglevel","info","-nostdin","-ss",f"{t:.6f}",
                  "-copyts","-start_at_zero","-protocol_whitelist","file,pipe","-i",source,
                  "-map","0:v:0","-vf",f"crop={w}:{h}:{x}:{y},{filters},showinfo",
                  "-frames:v","1","-an","-f","image2pipe","-vcodec","png","-"],timeout=20)
    hits=re.findall(r"\bpts_time:([0-9.eE+-]+)",p.stderr.decode("utf-8","replace"))
    # showinfo may log one extra buffered frame after the -frames:v 1
    # output limit stops the pipeline; the first hit is the frame that
    # becomes the PNG, so it is the timestamp to verify.
    if not hits or not p.stdout:return None
    pts=float(hits[0])
    if not math.isfinite(pts) or abs(pts-t)>.12:
        return None
    try:
        q=subprocess.run([tesseract,"stdin","stdout","-l","eng","--psm","7",
                          "-c","tessedit_char_whitelist=0123456789:","tsv"],
                         input=p.stdout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                         timeout=8,check=False)
    except subprocess.TimeoutExpired as e:
        raise PlanError("local OCR timed out") from e
    if q.returncode:raise PlanError("local Tesseract failed; check installed English OCR data")
    parts=[]
    for line in q.stdout.decode("utf-8","replace").splitlines()[1:]:
        cells=line.split("\t")
        if len(cells)>=12 and cells[0]=="5" and cells[11].strip():
            try:conf=float(cells[10])
            except ValueError:continue
            if conf<70:return None
            parts.append(cells[11].strip())
    val=clock_seconds("".join(parts))
    return (pts,val) if val is not None else None

def _ocr_frame(source,ffmpeg,tesseract,t,crop):
    # Different interpolation/polarity for tiny HUD glyphs. No fuzzy digit repair.
    # Low confidence may try the independent preprocessing, not lower the threshold.
    for filters in ("scale=-1:144:flags=neighbor,format=gray,negate",
                    "scale=-1:96:flags=lanczos,format=gray",
                    "scale=-1:144:flags=lanczos,format=gray,negate"):
        row=_ocr_variant(source,ffmpeg,tesseract,t,crop,filters)
        if row is not None:return row
    return None


def read_clock_sync(source,source_info,config,ffmpeg,progress=lambda s:None):
    if not isinstance(config,dict) or config.get("continuous_same_match") is not True:
        raise PlanError("confirm continuous recording of the same match before OCR")
    allowed={"roi","start","end","continuous_same_match"}
    if set(config)-allowed:raise PlanError("unsupported OCR configuration")
    executable=shutil.which("tesseract")
    if not executable:raise PlanError("local Tesseract missing; use manual anchors")
    executable=str(media.local_file(Path(executable).resolve(strict=True)))
    v=media.stream(source_info,"video")
    crop=_crop(config.get("roi"),int(v["width"]),int(v["height"]))
    duration=media.duration(source_info,"video")
    start=number(config.get("start",0),"OCR start")
    end=number(config.get("end",duration),"OCR end")
    if not 0<=start<end<=duration or not 10<=end-start<=7200:
        raise PlanError("clock OCR interval must be 10–7200 seconds inside recording")
    # Five distributed windows for long matches, three for short test footage.
    count=5 if end-start>=30 else 3
    centers=[start+.1+i*((end-start)-2.2)/(count-1) for i in range(count)]
    windows=[]
    for i,center in enumerate(centers):
        progress(f"試合時計を読み取り中 {i+1}/{count}")
        rows=[]
        for k in range(12):
            row=_ocr_frame(source,ffmpeg,executable,center+k*.167,crop)
            if row is not None:rows.append(row)
        if len(rows)<9:raise PlanError("clock OCR recognition insufficient; check ROI or use manual anchors")
        windows.append(rows)
    return infer_sync(windows)


# Provisional candidate ROIs for the LoL HUD clock (normalized [x, y, w, h]).
# The HUD clock sits at the top-center of the screen. These values are
# provisional and MUST be calibrated against real recordings (PC test):
# HUD scale changes or other resolutions (e.g. 2560x1440) may move the
# clock's relative position, so candidates may need to be added per
# resolution. A candidate that fails _crop for the frame size is skipped,
# not an error.
_AUTO_CLOCK_ROIS = (
    [0.455, 0.002, 0.09, 0.045],
    [0.43, 0.0, 0.14, 0.05],
    [0.40, 0.0, 0.20, 0.06],
    [0.47, 0.005, 0.06, 0.035],
)


def auto_clock_roi(source, source_info, ffmpeg, tesseract, progress=lambda s: None):
    """Find the HUD clock region (ROI) automatically.

    Tries each candidate ROI in _AUTO_CLOCK_ROIS at three probe times
    (25% / 50% / 75% of the recording) and counts how often the
    existing _ocr_frame() reads a valid MM:SS clock. The candidate
    with the most successful reads wins. Requires at least two probe
    times with a valid read; otherwise raises PlanError (the user is
    asked to enter the ROI by hand or use manual anchors).

    Reads must also be strictly increasing with probe time: a crop
    that cuts the clock can read a wrong-but-valid time, and a
    monotonic series is a cheap sanity check against such a crop.
    (A consistently truncated read can still pass this check, so the
    candidate list itself must be calibrated on real recordings.)

    No new OCR logic: the existing _ocr_frame() / _ocr_variant()
    (3 preprocessing variants, confidence >= 70, PSM 7) are reused.
    """
    v = media.stream(source_info, "video")
    width, height = int(v["width"]), int(v["height"])
    duration = media.duration(source_info, "video")
    if duration < 10:
        raise PlanError("自動同期には10秒以上の録画が必要です")
    probes = sorted({duration * f for f in (0.25, 0.5, 0.75)})
    best = None  # (reads, roi)
    for roi in _AUTO_CLOCK_ROIS:
        try:
            crop = _crop(roi, width, height)
        except PlanError:
            continue
        reads = []  # (probe PTS, clock seconds)
        for t in probes:
            row = _ocr_frame(source, ffmpeg, tesseract, t, crop)
            if row is not None:
                reads.append(row)
        if len(reads) < 2:
            continue
        if any(reads[i + 1][1] <= reads[i][1]
               for i in range(len(reads) - 1)):
            continue
        progress(f"時計の位置を確認中：候補 {roi} → {len(reads)}回読取")
        if best is None or len(reads) > best[0]:
            best = (len(reads), list(roi))
    if best is None:
        raise PlanError("時計の位置を自動で特定できませんでした（時計範囲を手入力することもできます）")
    return best[1]


def read_clock_sync_auto(source, source_info, config, ffmpeg, progress=lambda s: None):
    """Auto-detect the HUD clock ROI, then run the existing clock OCR.

    config is {"continuous_same_match": True} (optionally "start" /
    "end"). No ROI in config. Returns (sync, sync_report) exactly like
    read_clock_sync, except sync_report["method"] == "AUTO_CLOCK_OCR"
    and sync_report["auto_roi"] records the detected ROI.

    continuous_same_match must be True (same as read_clock_sync: never
    assume a continuous recording without the user's confirmation).
    Any failure raises PlanError with a clear reason; the caller must
    fall back to manual anchors, never to a guessed sync.
    """
    if not isinstance(config, dict) or config.get("continuous_same_match") is not True:
        raise PlanError("confirm continuous recording of the same match before OCR")
    allowed = {"start", "end", "continuous_same_match"}
    if set(config) - allowed:
        raise PlanError("unsupported OCR configuration")
    executable = shutil.which("tesseract")
    if not executable:
        raise PlanError("ローカルの Tesseract（文字読み取りソフト）がありません。インストールするか、手動で時刻合わせを入力してください")
    executable = str(media.local_file(Path(executable).resolve(strict=True)))
    roi = auto_clock_roi(source, source_info, ffmpeg, executable, progress)
    full_config = {"roi": roi, "continuous_same_match": True}
    for key in ("start", "end"):
        if key in config:
            full_config[key] = config[key]
    sync, report = read_clock_sync(source, source_info, full_config, ffmpeg, progress)
    report = dict(report)
    report["method"] = "AUTO_CLOCK_OCR"
    report["auto_roi"] = roi
    return sync, report
