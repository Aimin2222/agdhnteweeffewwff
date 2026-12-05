"""Coarse local reference style statistics, never copy frames or audio into output."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import numpy as np

from . import media


@dataclass(frozen=True)
class ReferenceStats:
    sample_seconds: float
    sampled_frames: int
    hard_cut_candidates: int
    median_candidate_interval: float | None
    mean_brightness: float
    mean_saturation_proxy: float
    median_motion_proxy: float

    def to_dict(self):
        return {"status":"PASS_COARSE_REFERENCE_ANALYSIS",**asdict(self),
                "semantic_camera_analysis":"NOT_RUN","effect_recognition":"NOT_RUN",
                "asset_reuse":False}


def analyze_frames(frames, fps=4):
    x=np.asarray(frames,dtype=np.uint8)
    if x.ndim!=4 or x.shape[-1]!=3 or len(x)<8:raise media.MediaError("reference requires at least 2s")
    y=x.astype(np.float32)/255
    # A coarse histogram discontinuity rejects much of the smooth camera motion.
    hist=[]
    for im in x:
        h=np.concatenate([np.bincount(im[:,:,k].ravel()//16,minlength=16) for k in range(3)])
        hist.append(h/(3*im.shape[0]*im.shape[1]))
    hist=np.asarray(hist)
    dif=np.abs(hist[1:]-hist[:-1]).sum(axis=1)/2
    # Pixel motion alone is not proof of a hard cut. Report candidates only.
    motion=np.mean(np.abs(y[1:]-y[:-1]),axis=(1,2,3))
    idx=[i+1 for i,(a,b) in enumerate(zip(dif,motion)) if a>.26 and b>.18]
    cuts=[]
    for i in idx:
        if not cuts or i-cuts[-1]>=max(1,fps//2):cuts.append(i)
    interval=float(np.median(np.diff(cuts)/fps)) if len(cuts)>=3 else None
    sat=(y.max(axis=3)-y.min(axis=3))/np.maximum(.02,y.max(axis=3))
    bright=.2126*y[:,:,:,0]+.7152*y[:,:,:,1]+.0722*y[:,:,:,2]
    return ReferenceStats(round(len(x)/fps,3),len(x),len(cuts),round(interval,3) if interval else None,
                          round(float(bright.mean()),4),round(float(sat.mean()),4),round(float(np.median(motion)),4))


def analyze_reference(path,ffmpeg,ffprobe):
    p=media.local_file(path,{".mp4",".mov",".mkv",".avi",".webm"})
    dur=min(180.,media.duration(media.probe(p,ffprobe),"video"))
    if dur<2:raise media.MediaError("reference under 2 seconds")
    w,h=160,90
    raw=media.call([ffmpeg,"-hide_banner","-v","error","-nostdin","-protocol_whitelist","file,pipe",
        "-i",p,"-t",f"{dur:.6f}","-map","0:v:0","-an","-vf",f"fps=4,scale={w}:{h}",
        "-pix_fmt","rgb24","-f","rawvideo","-"],timeout=180).stdout
    if len(raw)%(w*h*3):raise media.MediaError("invalid reference decode")
    return analyze_frames(np.frombuffer(raw,dtype=np.uint8).reshape((-1,h,w,3)))
