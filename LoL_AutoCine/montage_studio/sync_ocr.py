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
    if len(hits)!=1 or not p.stdout:return None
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
