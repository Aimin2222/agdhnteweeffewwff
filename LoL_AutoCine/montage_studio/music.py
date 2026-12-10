"""Bounded local PCM beat/energy analysis. No cloud, model or automatic download."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

import numpy as np

from .planner import PlanError


@dataclass(frozen=True)
class MusicAnalysis:
    beats: tuple[float, ...]
    bpm: float
    confidence: float
    energy: tuple[float, ...]
    energy_step: float = .5

    def energy_at(self, time: float) -> float:
        return self.energy[min(len(self.energy)-1,max(0,int(time/self.energy_step)))]


def energy_curve(pcm, rate: int = 11025):
    """Energy curve only (0.5s RMS, p90-normalized, 0..1).

    The energy part of analyze_pcm(), without the beat inference:
    a low beat confidence must never block the energy curve (music
    section auto-selection reads the whole file's energy, and a song
    with unreadable beats still has a readable energy curve). Pure
    function. Empty or non-finite PCM raises PlanError; silent PCM
    returns an all-zero curve (detect_climax() turns that into
    NO_CLEAR_CLIMAX, never an error).
    """
    y = np.asarray(pcm, dtype=np.float32)
    if y.ndim != 1 or len(y) == 0 or not np.isfinite(y).all():
        raise PlanError("energy curve requires non-empty finite mono PCM")
    if np.max(np.abs(y)) < 1e-4:
        block = round(rate * .5)
        return tuple(0.0 for _ in range(1 + (len(y) - 1) // block))
    e = []
    block = round(rate * .5)
    for i in range(0, len(y), block):
        e.append(float(np.sqrt(np.mean(y[i:i + block] ** 2))))
    cap = max(1e-5, float(np.percentile(e, 90)))
    return tuple(min(1., v / cap) for v in e)


def analyze_pcm(pcm, rate: int = 11025) -> MusicAnalysis:
    """Spectral flux and periodicity, with explicit low-confidence refusal.

    Beat-grid inference is a heuristic for steady-tempo music, not instrument
    separation or a validated tempo-map for music with tempo changes.
    """
    y=np.asarray(pcm,dtype=np.float32)
    if y.ndim!=1 or len(y)<rate*4 or len(y)>rate*900 or not np.isfinite(y).all():
        raise PlanError("music analysis requires 4–900 seconds of finite mono PCM")
    if np.max(np.abs(y))<1e-4:
        raise PlanError("music is silent")
    hop=round(rate/100); win=512
    count=1+(len(y)-win)//hop
    width=win//2+1
    w=np.hanning(win).astype(np.float32)
    onset=np.zeros(count,dtype=np.float32)
    previous=np.zeros(width,dtype=np.float32)
    for i in range(0,count,256):
        n=min(256,count-i)
        chunk=y[i*hop:(i+n-1)*hop+win]
        blocks=np.lib.stride_tricks.sliding_window_view(chunk,win)[::hop][:n]
        spec=np.log1p(np.abs(np.fft.rfft(blocks*w,axis=1)))
        prior=np.concatenate((previous[None,:],spec[:-1]),axis=0)
        onset[i:i+n]=np.maximum(0,spec-prior).sum(axis=1)
        previous=spec[-1]
    onset[0]=0
    # Keep transient peaks, remove steady spectral background.
    onset=np.maximum(0,onset-np.percentile(onset,65))
    scale=float(onset.max())
    if scale<=1e-7:
        raise PlanError("no musical transients; provide a verified beat map")
    onset/=scale
    hz=rate/hop
    low,high=round(hz*60/200),round(hz*60/60)
    scores=[]
    for lag in range(low,high+1):
        a,b=onset[:-lag],onset[lag:]
        denom=float(np.linalg.norm(a)*np.linalg.norm(b))
        corr=float(np.dot(a,b)/denom) if denom else 0
        # Slightly prefer 120 BPM only when the evidence is close (octave ambiguity).
        bpm=60*hz/lag
        scores.append((corr-.025*abs(np.log2(bpm/120)),corr,lag))
    _,confidence,lag=max(scores)
    if confidence<.22:
        raise PlanError(f"beat confidence too low ({confidence:.3f}); supply beat times")
    # Refine phase from onset mass at the candidate period.
    phases=np.array([onset[p::lag].sum() for p in range(lag)])
    phase=int(phases.argmax())
    times=[]; used=set()
    radius=max(2,round(.065*hz))
    for target in range(phase,count,lag):
        left,right=max(0,target-radius),min(count,target+radius+1)
        k=left+int(np.argmax(onset[left:right]))
        if onset[k]<.08:
            k=target
        if k in used:continue
        used.add(k)
        # FFT windows are centered within their analysis frame.
        times.append((k*hop+win/2)/rate)
    if len(times)<4:
        raise PlanError("fewer than four inferred beats")
    e=[]
    block=round(rate*.5)
    for i in range(0,len(y),block):
        e.append(float(np.sqrt(np.mean(y[i:i+block]**2))))
    cap=max(1e-5,float(np.percentile(e,90)))
    e=tuple(min(1.,v/cap) for v in e)
    return MusicAnalysis(tuple(times),round(60*hz/lag,3),round(confidence,4),e)


def supplied_beats(times, duration):
    if not isinstance(times,list) or len(times)<4 or len(times)>10000:
        raise PlanError("beat map requires 4–10000 seconds-valued beats")
    if any(isinstance(t,bool) or not isinstance(t,(int,float)) or not isfinite(t) or not 0<=t<duration for t in times):
        raise PlanError("beat outside selected music")
    if any(b-a<.12 for a,b in zip(times,times[1:])):
        raise PlanError("beat map must be strictly ascending and separated")
    avg=(times[-1]-times[0])/(len(times)-1)
    return MusicAnalysis(tuple(float(t) for t in times),round(60/avg,3),1.,(.5,))
