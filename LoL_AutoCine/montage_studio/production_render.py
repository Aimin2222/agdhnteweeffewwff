"""Normalized FFmpeg segments, event-protected camera cutaways and media QA."""
from __future__ import annotations

import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
import re

from . import media
from .direction import (ADOPTED_EFFECTS, EFFECT_ORDER, EFFECT_TAIL,
                        KILL_MOMENT_EFFECTS, validate_style)
from .presentation import impact_filter_fragments
from .planner import FPS, PlanError

# fix33 (PC 2026-12-12): pad rejects a frame whose size/format
# changed without graph reinitialization on some FFmpeg builds.
# Pin SAR and pixel format BEFORE every pad and let pad
# re-evaluate its offsets per frame, so a source whose coded
# size/SAR changes mid-stream cannot trip Parsed_pad.
# fix46: flags=lanczos -- the default bilinear scaler
# softened replay footage on every resize (Aimin: coarse).
NORMALIZE=("fps=60,scale=1920:1080:force_original_aspect_ratio=decrease:"
           "force_divisible_by=2:flags=lanczos,setsar=1,format=yuv420p,"
           "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,format=yuv420p")
NORMALIZE_DRAFT=("fps=60,scale=960:540:force_original_aspect_ratio=decrease:"
                 "force_divisible_by=2,setsar=1,format=yuv420p,"
                 "pad=960:540:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,format=yuv420p")
# Vertical 9:16 (Shorts, design section 4.3): normalize to 1920x1080
# first (same base as NORMALIZE, so the crop origin is identical for
# any input resolution), centre-crop the middle 9:16 slice
# (ih*9/16 wide, 607.5px at 1080p), then upscale to 1080x1920.
# v1 is a FIXED centre crop: montage_studio does not know where the
# kill is on screen, so a tracking crop is a v2 task.
NORMALIZE_VERTICAL=("fps=60,scale=1920:1080:force_original_aspect_ratio=decrease:"
           "force_divisible_by=2:flags=lanczos,setsar=1,format=yuv420p,"
           "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,"
           "crop=ih*9/16:ih,scale=1080:1920:flags=lanczos,setsar=1,format=yuv420p")
NORMALIZE_DRAFT_VERTICAL=("fps=60,scale=960:540:force_original_aspect_ratio=decrease:"
                 "force_divisible_by=2,setsar=1,format=yuv420p,"
                 "pad=960:540:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,"
                 "crop=ih*9/16:ih,scale=540:960:flags=lanczos,setsar=1,format=yuv420p")
# Aspect of a rendered segment / output. "16:9" is the existing
# horizontal output; "9:16" is the vertical Shorts output.
ASPECT_HORIZONTAL="16:9"
ASPECT_VERTICAL="9:16"
ASPECTS=(ASPECT_HORIZONTAL,ASPECT_VERTICAL)
# fix38: CRF17 -> 20 (CQ21 twin, lighter files).
# fix46: quality first (replay looked coarse): segment
# CRF18 (preset stays fast: medium made CPU-fallback
# renders crawl on synthetic tests; CRF is the quality lever).
# Segments are re-encoded at assemble, so
# they must start near-lossless.  File size grows ~1.5x.
ENCODE=["-c:v","libx264","-preset","fast","-crf","16","-threads","4",
        "-pix_fmt","yuv420p","-g","60","-keyint_min","60","-sc_threshold","0","-bf","0",
        "-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000","-ac","2"]
# NVENC (Trial encoder_args, ported): same tail as ENCODE so only the
# codec head differs. CQ 21 is roughly comparable to CRF 20 for game
# (fix38: CQ18/CRF17 gave ~40Mbps / 110MB for 22s; CQ21/CRF20
# targets 15-20Mbps with no visible loss on game footage).
# footage (Trial comment, effects.py:694-695). -r is not added: the
# NORMALIZE fps=60 filter already fixes the frame rate, same as ENCODE.
# fix35-A: this constant is now only the FIRST ladder profile
# (media.NVENC_PROFILES[0]) kept for reference/compatibility --
# production renders use whichever profile media's ladder actually
# adopted on this GPU (the p5/-tune head is rejected by the user's
# Pascal GTX 1070 Ti), via _nvenc_segment_encode() below.
ENCODE_NVENC=["-c:v","h264_nvenc","-preset","p5","-tune","hq","-rc","vbr",
              "-cq","18","-b:v","0","-maxrate","50M","-bufsize","100M","-threads","4",  # fix53: 1080p clean, quality over size
              "-pix_fmt","yuv420p","-g","60","-keyint_min","60","-sc_threshold","0","-bf","0",
              "-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000","-ac","2"]
# Draft stays libx264 on purpose (fix35-A): a draft is a fast
# timing/composition check at 960x540, where ultrafast CPU encode
# is already quick, and it must never depend on a GPU, a driver, or
# the NVENC probe -- preview has to work on any machine, including
# while the GPU is busy filming the replay.
ENCODE_DRAFT=["-c:v","libx264","-preset","ultrafast","-crf","28","-threads","4",
              "-pix_fmt","yuv420p","-g","60","-keyint_min","60","-sc_threshold","0","-bf","0",
              "-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000","-ac","2"]
RENDERER_VERSION="AC_STUDIO_SEGMENTS_V1"

ENCODER_POLICIES=("auto","nvenc","cpu")


def resolve_encoder(policy, ffmpeg):
    """Resolve an encoder policy to the encoder name. Returns (name, reason).

    - "cpu" -> ("libx264", "") without probing.
    - "auto" (default) -> probe; ("h264_nvenc", "") on success,
      ("libx264", reason) on failure (silent fallback is fine here).
    - "nvenc" -> probe; ("h264_nvenc", "") on success, PlanError on
      failure: an explicit request silently falling back to libx264
      would be a lie.
    - Any other policy value raises PlanError.
    The probe result is cached per ffmpeg path inside media.probe_nvenc.
    """
    if policy not in ENCODER_POLICIES:
        raise PlanError("エンコーダの指定が不正です（auto / nvenc / cpu）")
    if policy=="cpu":
        return "libx264",""
    ok,reason=media.probe_nvenc(ffmpeg)
    if ok:
        return "h264_nvenc",""
    if policy=="nvenc":
        raise PlanError("NVENC を指定しましたが、NVENC が使えません"
                        +(f"（{reason}）" if reason else "")+"。CPU（libx264）にするか、自動にしてください")
    return "libx264",reason


# fix35-A GPU decode: when NVENC is adopted, video inputs are also
# decoded on the GPU (NVDEC via -hwaccel cuda, frames downloaded to
# system memory for the filter graph) and encoded with the adopted
# NVENC profile.  GPU *filters* (scale_cuda etc.) are deliberately
# NOT used: the segment graph is built from CPU-only filters (eq /
# curves / overlay / drawtext / subtitles / vidstab ...), so a
# scale_cuda would need hwupload/hwdownload around every CPU stage
# and would risk breaking the whole graph's format negotiation for
# one resize.  Decode + encode on the GPU is the safe win; the
# filters stay CPU.  If GPU decode fails for any reason the same
# render is retried once with CPU decode (same encoder) -- a
# decode-path problem must never stop a production.
#
# fix63 heavy-filter inventory (1842: renders were CPU-bound):
#   minterpolate blend (warp/dedupe) -- no CUDA equivalent in
#     FFmpeg at all; reduced by skipping exactly-1.0x pieces
#     and by the duplicate-ratio gate, not by GPU.
#   glow gblur+curves+blend in gbrp -- no gblur_cuda; reduced
#     by running the branch at half resolution.
#   grade eq/curves/colorbalance/huesaturation x3, lut3d
#     tetrahedral, unsharp, vignette, scale eval=frame pulses,
#     xfade dissolve -- all CPU-only filters; xfade_opencl
#     exists but needs an OpenCL device/context the bundled
#     BtbN build + Pascal driver path has never been verified
#     on, and frames would still download for the CPU grade.
#   scale/pad/overlay -- scale_cuda/overlay_cuda exist, but
#     every use here is sandwiched between CPU filters, so
#     hwupload+hwdownload per stage costs more than the CPU
#     scale it replaces.  The one place frames could stay on
#     GPU end-to-end (assemble) is instead stream-copied by
#     the smart-cut path below, which is faster than any
#     GPU filter.
GPU_DECODE_ARGS=["-hwaccel","cuda"]
_SEGMENT_AUDIO_ARGS=["-c:a","pcm_s16le","-ar","48000","-ac","2"]


def _gpu_decode_args(encoder,draft=False):
    """Input args for GPU decode, or [] (CPU decode).

    Only with an adopted NVENC encoder and never for drafts
    (draft is libx264 by design, see ENCODE_DRAFT)."""
    return list(GPU_DECODE_ARGS) if encoder=="h264_nvenc" and not draft else []


def _nvenc_segment_encode(ffmpeg):
    """Segment encode args from the adopted NVENC profile.

    Raises MediaError (with the ladder's Japanese reason) when no
    profile could be adopted, so render_checked's existing
    NVENC -> libx264 retry handles it."""
    args=media.nvenc_encode_args(ffmpeg)
    if args is None:
        _ok,reason=media.probe_nvenc(ffmpeg)
        raise media.MediaError(
            "NVENC の採用プロファイルがありません"
            +(f"（{reason}）" if reason else ""))
    return [*args,*_SEGMENT_AUDIO_ARGS]


def _strip_gpu_decode(args):
    """args with every `-hwaccel cuda` input pair removed."""
    out=[];skip=False
    for arg in args:
        if skip:
            skip=False
            continue
        if str(arg)=="-hwaccel":
            skip=True
            continue
        out.append(arg)
    return out


def _call_with_gpu_decode(args,dst,*,gpu_decode,progress_fraction=None,
                          total_seconds=None,timeout=1200):
    """media.call, retrying once with CPU decode on failure.

    `gpu_decode` says args carry -hwaccel cuda input pairs.  On a
    MediaError the partial candidate at dst is deleted (the retry
    is also -n, never overwrite) and the identical render runs
    with CPU decode and the same encoder.  Returns True when the
    GPU-decode attempt produced the output, False when the CPU
    retry did (or when gpu_decode was off).  A second failure
    propagates to the caller's encoder/style fallback."""
    kwargs={}
    if progress_fraction is not None:
        kwargs={"progress_fraction":progress_fraction,
                "total_seconds":total_seconds}
    try:
        media.call(args,timeout=timeout,**kwargs)
        return bool(gpu_decode)
    except media.MediaError:
        if not gpu_decode:
            raise
        if dst is not None:
            media.prepare_candidate(dst)
        media.call(_strip_gpu_decode(args),timeout=timeout,**kwargs)
        return False


def sec(n): return f"{n/FPS:.9f}"


def _normalize_for(draft,aspect):
    """Normalize filter for a (draft, aspect) combination. Unknown
    aspect fails loudly: a vertical/horizontal mix-up must never
    silently render the wrong shape."""
    if aspect==ASPECT_VERTICAL:
        return NORMALIZE_DRAFT_VERTICAL if draft else NORMALIZE_VERTICAL
    if aspect==ASPECT_HORIZONTAL:
        return NORMALIZE_DRAFT if draft else NORMALIZE
    raise media.MediaError("縦横の指定が不正です（16:9 / 9:16）")


def _size_for(draft,aspect):
    """(width, height) of a rendered segment for (draft, aspect)."""
    if aspect==ASPECT_VERTICAL:
        return (540,960) if draft else (1080,1920)
    if aspect==ASPECT_HORIZONTAL:
        return (960,540) if draft else (1920,1080)
    raise media.MediaError("縦横の指定が不正です（16:9 / 9:16）")


def _expected_size(draft,aspect):
    """Expected (width, height) a verify function checks for."""
    return _size_for(draft,aspect)


def is_highlight_shot(shot):
    """True for a 見せ場 / finale shot whose 3D footage is the
    main picture (fix56, 0153 harsh reviews: the normal version
    was HUD-burned recording with 3D as a <=30% cutaway and the
    subject at 5-12% of frame height).

    The shot dict carries no explicit highlight flag (that lives
    in the auto-judgment row, which render never sees), so it is
    derived from what the shot does carry: the finale tail, a
    climax-aligned anchor, or a multi-kill (2+ kill events).
    Explicit flags are honoured when a future plan provides
    them.  An ordinary single-kill shot is NOT a highlight: it
    keeps the recording-main accent balance."""
    if not isinstance(shot,dict):
        return False
    if shot.get("finale_tail") or shot.get("climax_aligned") \
            or shot.get("highlight") \
            or shot.get("capture_role") in ("highlight","finale"):
        return True
    kills=sum(1 for e in shot.get("events") or ()
              if isinstance(e,dict) and e.get("role")=="kill")
    return kills>=2


# fix56: recording window kept around the kill on a highlight /
# finale shot.  The 3D camera carries the approach and the
# linger; the recording only proves the kill itself, briefly.
HIGHLIGHT_PROTECTED_BEFORE_FRAMES=30   # -0.50s
HIGHLIGHT_PROTECTED_AFTER_FRAMES=36    # +0.60s


def protected_ranges(shot):
    """Keep original gameplay around every paired event.

    Protected window is -1.2/+1.4 seconds.  Widened again
    2026-12-11 (Aimin: the kill scene itself was not visible):
    the approach, the kill and the immediate aftermath stay on
    the original gameplay footage, and the filmed 3D camera only
    accents the outer parts -- or, on the finale, the long tail
    after the protected window, janetto-style.

    fix56: on a highlight / finale shot the window shrinks to
    -0.5/+0.6s so the filmed 3D is the main footage there (the
    crossfade half-width still ends >=0.35s before the kill, so
    a dissolve never touches the kill moment).  Ordinary shots
    are unchanged.
    """
    n=shot["output_end"]-shot["output_start"]
    if is_highlight_shot(shot):
        before,after=(HIGHLIGHT_PROTECTED_BEFORE_FRAMES,
                      HIGHLIGHT_PROTECTED_AFTER_FRAMES)
    else:
        before,after=72,84
    ranges=[]
    for event in shot["events"]:
        at=event["output_frame"]-shot["output_start"]
        if type(at) is not int or not 0<=at<n:
            raise media.MediaError("event frame outside shot")
        lo=max(0,at-before);hi=min(n,at+after)
        if ranges and lo<=ranges[-1][1]:
            ranges[-1]=(ranges[-1][0],max(hi,ranges[-1][1]))
        else:
            ranges.append((lo,hi))
    return ranges


# A cutaway shorter than its crossfade never reaches full 3D and
# reads as a blink/jump, not a camera move (Aimin 2026-12-11:
# short 3D inserts at both shot ends made the montage jerk).
# 18 frames (0.30s) is the shortest range that can still host a
# real dissolve plus a >=0.1s full-3D plateau once the fade is
# shortened to fit the range (_cutaway_fade_seconds); the old
# 12-frame (0.2s) tail insert is dropped and that stretch stays
# recording.
MIN_CUTAWAY_FRAMES=18
# Crossfade width at each cutaway boundary (seconds, fix36-B).
# The fade is centred on the boundary: half before it the 3D
# camera starts mixing in, half after it is fully 3D (and vice
# versa on the way back).  The kill is >=1.2s from any boundary,
# so even the 0.35s half-width ends >=0.85s before the kill and
# a crossfade never touches the kill moment.  Lengthened
# 0.30 -> 0.40 -> 0.70s (Aimin 2026-12-12: make the camera and
# the recording <-> 3D switch smoother, scenes connected); the
# descent start already matches the recording angle, so a
# longer dissolve reads as one continuous camera move instead
# of a cut.  Short ranges get a proportionally shorter fade
# (see _cutaway_fade_seconds) so they still reach full 3D.
CUTAWAY_CROSSFADE_SECONDS=0.30  # fix44: long dissolve = double exposure
# Weak temporal blend applied ONLY inside a transition window
# (cutaway crossfade / scene xfade), fix36-B: 1/8 of the
# previous frame softens the velocity discontinuity at the
# switch (the perceived "jump") without ghosting the rest of
# the shot -- outside the window the filter is bypassed and
# the picture is bit-identical to no tmix at all.
TRANSITION_TMIX_WEIGHTS="1 7"


def _cutaway_fade_seconds(a,b,n):
    """Crossfade width for one cutaway range (a, b) of n frames.

    The full CUTAWAY_CROSSFADE_SECONDS wherever the range can
    host it; shortened for short ranges so the 3D picture still
    reaches full opacity for a >=0.1s plateau instead of
    swelling and retreating without ever arriving (the blink
    MIN_CUTAWAY_FRAMES guards against).  An edge range (touching
    the shot start/end) fades at one boundary only, so half the
    fade sits inside it; an interior range fades at both ends.
    Never below 0.20s: a kept range always dissolves, never cuts.
    """
    length=(b-a)/FPS
    if a==0 or b==n:
        cap=2*max(0.0,length-0.10)
    else:
        cap=max(0.0,length-0.10)
    # Floor to whole milliseconds so rounding never eats the
    # guaranteed 0.1s full-3D plateau.
    return math.floor(min(CUTAWAY_CROSSFADE_SECONDS,
                          max(0.20,cap))*1000+1e-6)/1000


def cutaway_ranges(shot):
    """Filmed-3D ranges: the outer parts outside the protected
    recording window, capped at ~30% of the shot (Aimin
    2026-12-11: recording gameplay is the main footage, about
    7割; the 3D camera is the accent, about 3割, and never
    replaces the kill moment).  The normal 3.6s shot sits at
    48/216 = 22% cutaway once the 0.2s tail blink is dropped;
    the cap only bites on unusually long non-finale shots.  The
    finale's long tail is exempt -- that linger is the
    janetto-style ending.  Ranges shrink from the shot edges
    inward, keeping the part adjacent to the protected window,
    and never below MIN_CUTAWAY_FRAMES.

    fix56: highlight / finale shots are exempt from the 30%
    cap and, with their shrunken protected window, the 3D
    footage is the main picture there (0153: every extracted
    normal-version frame was HUD recording).  Ordinary shots
    keep the 30% accent cap exactly as before.

    fix63 rescue: a standard pre1.5/post1.2 shot whose beat
    quantisation shaved the pre-roll (kill at ~1.4s) leaves
    <18 frames outside the -1.2/+1.4s protected window on
    both edges, so it had NO cutaway range and filming
    HOLDed / stayed recording even though the same shot at
    exactly pre1.5 gets an 18-frame head cutaway.  When no
    range exists at all, shrink the protected window on the
    roomier edge just enough to host one MIN_CUTAWAY_FRAMES
    range, keeping >=0.6s of recording between the dissolve
    boundary and the nearest event (the crossfade half-width
    ends >=0.45s before the kill); that one minimum range may
    exceed the 30% accent cap on a very short shot -- being
    filmable at all wins.  Shots too short for even that
    still return no range, as before."""
    n=shot["output_end"]-shot["output_start"]
    keep=protected_ranges(shot); out=[];cursor=0
    for a,b in keep:
        if a-cursor>=MIN_CUTAWAY_FRAMES:out.append((cursor,a))
        cursor=b
    if n-cursor>=MIN_CUTAWAY_FRAMES:out.append((cursor,n))
    if not out and keep and shot.get("events"):
        ats=[e["output_frame"]-shot["output_start"]
             for e in shot["events"]]
        head_gap,tail_gap=keep[0][0],n-keep[-1][1]
        # Roomier edge first (least protection given up).
        sides=[("head",head_gap),("tail",tail_gap)]
        sides.sort(key=lambda item:-item[1])
        for side,_gap in sides:
            if side=="head" and min(ats)-MIN_CUTAWAY_FRAMES>=36:
                return [(0,MIN_CUTAWAY_FRAMES)]
            if side=="tail" and n-MIN_CUTAWAY_FRAMES-max(ats)>=36:
                return [(n-MIN_CUTAWAY_FRAMES,n)]
    if is_highlight_shot(shot):
        return out
    cap=int(n*0.30)
    total=sum(b-a for a,b in out)
    if total<=cap:
        return out
    # Shrink proportionally, keeping >=MIN_CUTAWAY_FRAMES each
    # when the cap allows.
    shrunk=[]
    for a,b in out:
        keep_len=(max(MIN_CUTAWAY_FRAMES,int((b-a)*cap/total))
                  if cap>=MIN_CUTAWAY_FRAMES*len(out) else (b-a)*cap//total)
        keep_len=min(b-a,keep_len)
        if a==0:
            shrunk.append((b-keep_len,b))
        else:
            shrunk.append((a,a+keep_len))
    return [(a,b) for a,b in shrunk if b-a>=MIN_CUTAWAY_FRAMES] or out[:1]


def _validated_capture_ranges(ranges,n):
    """Normalize explicit filmed-3D overlay ranges, or None.

    fix64: the multiangle contrast structure passes its climax
    ranges explicitly (multiangle.contrast_3d_ranges) instead of
    the accent cutaway_ranges above.  None means "derive the
    accent ranges as before"; an explicit list (possibly empty:
    recording-only shot) must tile inside [0, n] in order
    without overlap, so the overlay can never show an instant
    twice or out of order.  Invalid ranges fail loudly."""
    if ranges is None:
        return None
    out=[]
    cursor=0
    for item in ranges:
        try:
            a,b=item
        except (TypeError,ValueError) as exc:
            raise media.MediaError(
                "3D表示区間の指定が不正です") from exc
        if type(a) is not int or type(b) is not int \
                or not cursor<=a<b<=n:
            raise media.MediaError("3D表示区間の指定が不正です")
        out.append((a,b));cursor=b
    return out


# fix59 D5: recording footage keeps its ORIGINAL framing size.
# The fix56 1.42x centre-crop zoom is removed (Aimin
# 2026-12-14: recording sections at original size; replay/3D
# sizing may still change).  RECORDING_CROP_ZOOM=1.0 makes
# recording_crop_filter() return "" (no crop, no enlarge), so
# the recording branch is only normalized to the output size
# like the filmed branch.  The shot
# carries no subject screen coordinates today, so the crop
# centre defaults to horizontally centred and slightly above
# vertical centre (the LoL action sits above the HUD); a future
# plan may carry subject_center=[x,y] (0..1) or per-event
# screen_x/screen_y, which are honoured and clamped so the crop
# window always stays inside the frame.  Vertical (9:16) output
# already centre-crops hard and is left alone.  The filmed 3D
# branch is never cropped: its camera already frames the subject
# (25-35% occupancy target; the 35-45% proposal was rejected
# centrally as too tight for skill effects).
RECORDING_CROP_ZOOM=1.0
RECORDING_CROP_MAX_ZOOM=1.50
RECORDING_CROP_CENTER=(0.50,0.41)


def _recording_crop_center(shot):
    """Crop centre (x, y) in 0..1 frame fractions for a shot."""
    def pair(value):
        if isinstance(value,(list,tuple)) and len(value)==2:
            try:
                x,y=float(value[0]),float(value[1])
            except (TypeError,ValueError):
                return None
            if math.isfinite(x) and math.isfinite(y):
                return (min(1.,max(0.,x)),min(1.,max(0.,y)))
        return None
    if isinstance(shot,dict):
        found=pair(shot.get("subject_center"))
        if found:
            return found
        for event in shot.get("events") or ():
            if isinstance(event,dict):
                found=pair((event.get("screen_x"),
                            event.get("screen_y")))
                if found:
                    return found
    return RECORDING_CROP_CENTER


def recording_crop_filter(shot,size,aspect=ASPECT_HORIZONTAL):
    """Crop+enlarge chain for the recording branch, or "".

    Applied after NORMALIZE (known frame size) and before the
    trim, so draft and full renders compose identically.  The
    output is exactly ``size`` again, so every downstream filter
    (warp, cutaway overlay, effects, callout) is unchanged."""
    if aspect==ASPECT_VERTICAL:
        return ""
    zoom=min(RECORDING_CROP_ZOOM,RECORDING_CROP_MAX_ZOOM)
    if zoom<=1.01:
        return ""
    frac=1.0/zoom
    cx,cy=_recording_crop_center(shot)
    # Crop-window origin as a fraction of the available slack,
    # clamped so the window never leaves the frame.
    slack=1.0-frac
    ox=min(1.,max(0.,(cx-frac/2)/slack)) if slack>0 else 0.
    oy=min(1.,max(0.,(cy-frac/2)/slack)) if slack>0 else 0.
    return (f",crop=w='trunc(iw*{frac:.4f}/2)*2'"
            f":h='trunc(ih*{frac:.4f}/2)*2'"
            f":x='trunc((iw-ow)*{ox:.4f}/2)*2'"
            f":y='trunc((ih-oh)*{oy:.4f}/2)*2'"
            f",scale={size[0]}:{size[1]}:flags=lanczos"
            f",setsar=1,format=yuv420p")


def _cutaway_graph(ranges,n):
    """Filter fragment mixing the filmed camera over [game].

    Input labels: [game] (recording) and [cam] (filmed 3D), both
    already normalized/trimmed to n frames.  Output label [v].
    Each range gets its own alpha-faded branch of [cam] and an
    overlay whose enable window is widened by the crossfade
    half-width, so the switch is a long crossfade (0.70s where
    the range allows, _cutaway_fade_seconds) centred on the
    boundary instead of a hard cut between two very different
    angles (the jerk Aimin reported).  A range touching the
    shot start/end does not fade at that edge: the descent
    start already matches the recording angle, and the finale
    tail should linger, not dissolve away.  fix44: no tmix
    ghosting inside the fade (mosaic-like switch); the kill
    sits >=0.85s outside every window."""
    parts=[]
    if len(ranges)==1:
        parts.append("[cam]split=1[cam0]")
    else:
        labels="".join(f"[cam{i}]" for i in range(len(ranges)))
        parts.append(f"[cam]split={len(ranges)}{labels}")
    current="game"
    windows=[]
    for i,(a,b) in enumerate(ranges):
        fade=_cutaway_fade_seconds(a,b,n)
        half=fade/2
        fades="format=yuva420p"
        if a>0:
            fades+=f",fade=t=in:st={max(0.,a/FPS-half):.6f}:d={fade:.3f}:alpha=1"
            windows.append((max(0.,a/FPS-half),a/FPS+half))
        if b<n:
            fades+=f",fade=t=out:st={max(0.,b/FPS-half):.6f}:d={fade:.3f}:alpha=1"
            windows.append((max(0.,b/FPS-half),min(n/FPS,b/FPS+half)))
        parts.append(f"[cam{i}]{fades}[camf{i}]")
        lo=max(0.,a/FPS-half) if a>0 else 0.
        hi=min(n/FPS,b/FPS+half) if b<n else n/FPS
        out_label="vmix" if i==len(ranges)-1 else f"mix{i}"
        parts.append(f"[{current}][camf{i}]overlay=shortest=1:eof_action=endall:"
                     f"enable='gte(t,{lo:.6f})*lt(t,{hi:.6f})'[{out_label}]")
        current=out_label
    # fix44 (Aimin: mosaic-like scene switches): the weak tmix
    # ghosted the previous frame into the dissolve; stacked on
    # the alpha crossfade it read as blocky noise.  The long
    # crossfade alone connects the scenes now.
    parts.append("[vmix]null[v]")
    return ";".join(parts)+";"


def _event_times(shot):
    """Segment-local seconds of each event in the shot, in order.

    Events without a usable output_frame (hand-built test shots)
    are skipped: a missing frame cannot be placed on the timeline,
    and skipping it must never stop a render."""
    start = shot.get("output_start", 0)
    times = []
    for e in shot.get("events", ()):
        frame = e.get("output_frame") if isinstance(e, dict) else None
        if isinstance(frame, int) and not isinstance(frame, bool):
            times.append((frame - start) / FPS)
    return times


def _gate_expr(shot, before=-0.10, after=0.45):
    """Numeric 0/1 gate expression for the kill-moment window around
    each event: kill+0.10s to kill+0.45s (2026-12-12 rebuild; the
    old +0.15..+0.90s window was far too long).  Effects
    punctuate the aftermath, never the kill itself.
    "0" when the shot has no events."""
    parts = [f"between(t,{max(0., t - before):.3f},{t + after:.3f})"
             for t in _event_times(shot)]
    return "+".join(parts) if parts else "0"


def _enable_gate(shot, before=-0.10, after=0.45):
    """FFmpeg enable='...' expression for the kill-moment window.
    None when the shot has no events: kill-moment effects then do
    not apply at all."""
    return "'" + _gate_expr(shot, before, after) + "'" if _event_times(shot) else None


def callout_text(shot):
    """Kill-callout text for a shot (Trial effects.auto_title logic,
    adapted): the count of kill-role events in the shot. Assist-only
    shots say ASSIST / N ASSISTS; a shot with neither kills nor
    assists has no callout (None)."""
    roles = [e.get("role") for e in shot.get("events", ())]
    kills = sum(1 for r in roles if r == "kill")
    if kills:
        label = {1: "KILL", 2: "DOUBLE KILL", 3: "TRIPLE KILL",
                 4: "QUADRA KILL"}.get(kills, "PENTA KILL")
        # fix48 name-plate: who died, so the kill has a marker
        # even when the victim is small in frame (1610).
        victims = []
        for e in shot.get("events", ()):
            if e.get("role") == "kill":
                name = str(e.get("victim") or "").strip()
                name = "".join(ch for ch in name
                               if ch not in "{}<>\\'\"")[:24]
                if name and name not in victims:
                    victims.append(name)
        if victims:
            label += "  " + " / ".join(victims)
        return label
    assists = sum(1 for r in roles if r == "assist")
    if assists:
        return "ASSIST" if assists == 1 else f"{assists} ASSISTS"
    return None


@lru_cache(maxsize=1)
def find_jp_font():
    """First existing Japanese-capable font (Trial effects.find_jp_font).
    Windows JP fonts first, DejaVu as a fallback. None when no font is
    found: the kill callout is then skipped, never a production stop."""
    cands = [
        r"C:\Windows\Fonts\meiryo.ttc", r"C:\Windows\Fonts\YuGothB.ttc",
        r"C:\Windows\Fonts\YuGothM.ttc", r"C:\Windows\Fonts\msgothic.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


def _esc_font(path):
    # Common filtergraph path escaping (fix26-11): colon, quote,
    # backslash, comma, semicolon, brackets and '=' are all escaped;
    # Windows drive paths keep forward slashes.
    return media.escape_filter_path(path)


def _effect_filters(effects, shot, size):
    """Plain-FFmpeg filter fragments for the adopted effects
    (effects-nvenc-shorts-design.md section 3.3, ported from Trial
    effects._build_video_effect_filters and build_graph).

    Order is Trial EFFECT_ORDER, with grain and bars last (same order
    as Trial build_graph). Only strengths > 0.001 apply (Trial's own
    cutoff). Kill-moment effects are gated by enable around each event;
    whole-shot effects apply to the whole shot. No resolution is
    hardcoded: size is (width, height) -- full 1920x1080, draft
    960x540 -- so the draft shares the same filter code.

    One Trial deviation, forced by FFmpeg: the scale filter does not
    support the enable (timeline) option on this FFmpeg, so zoom_blur
    gates its zoom amplitude inside the scale expression instead
    (factor 1 outside the window, so scale + crop are identity there).
    """
    w, h = size
    # fix42 (Aimin: block-noise transitions look cheap): glitch
    # and grain are abolished -- dropped even from old plans /
    # manual presets, never rendered as noise again.
    e = {k: v for k, v in effects.items()
         if v > 0.001 and k not in ("glitch", "grain")}
    if not e:
        return []
    # One punctuation only (2026-12-12 rebuild): flash, chroma,
    # glitch, zoom/radial blur and motion-camera shake used to
    # stack in the same window and read as broken video.  Keep
    # the strongest single one (flash wins ties); the rest are
    # dropped even for old plans / manual presets.
    punctuation = ("flash", "chroma_leak", "zoom_blur",
                   "radial_blur", "motion_camera", "spin_motion",
                   "film_burn")
    reference = {"flash": 0.15, "chroma_leak": 0.08,
                 "zoom_blur": 0.1, "radial_blur": 0.1,
                 "motion_camera": 0.1, "spin_motion": 0.1,
                 "film_burn": 0.1}
    present = [name for name in punctuation if name in e]
    if len(present) > 1:
        keep = max(present, key=lambda name: (
            e[name] / reference[name], -punctuation.index(name)))
        for name in present:
            if name != keep:
                del e[name]
    gate = _enable_gate(shot)
    f = []
    k = e.get("motion_camera")
    if k:
        # Gentle drift only; the old 94% crop + sine shake fought
        # the camera-smoothness work.
        amp = 1.5 + 4.0 * k
        f.append(f"crop=w=iw*0.985:h=ih*0.985:x='(iw-ow)/2+sin(2*PI*t/4.5)*{amp:.2f}':y='(ih-oh)/2+cos(2*PI*t/5.2)*{amp * 0.55:.2f}',scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p")
    k = e.get("zoom_blur")
    if k and gate:
        # Zoom punch 1.00 -> up to 1.04 -> 1.00 over 0.35s,
        # ease-out, no tmix ghosting (2026-12-12 rebuild).
        z = min(0.04, 0.16 * k)
        pulses = [f"if(between(t,{t + 0.10:.9f},{t + 0.45:.9f}),"
                  f"sin(PI*(t-{t + 0.10:.9f})/0.35),0)"
                  for t in _event_times(shot)]
        pulse = pulses[0] if len(pulses) == 1 else \
            "max(" + ",".join(pulses) + ")"
        f.append(f"scale=w='{w}*(1+{z:.4f}*{pulse})':h='{h}*(1+{z:.4f}*{pulse})':eval=frame,setsar=1,format=yuv420p,crop={w}:{h}:x='(iw-ow)/2':y='(ih-oh)/2'")
    k = e.get("radial_blur")
    if k and gate:
        # fix44: gated blur instead of tmix ghosting (mosaic feel).
        f.append(f"gblur=sigma={1.5 + 4.0 * k:.2f}:steps=1:enable={gate}")
    k = e.get("chroma_leak")
    if k and gate:
        px = max(1, min(3, round(12 * k * w / 1920)))
        f.append(f"rgbashift=rh={px}:bh=-{px}:enable={gate}")
    k = e.get("flash")
    if k and gate:
        # Amplitude capped at 0.12 (old: up to 0.54, the whole
        # frame went white), decaying inside ~0.12s.
        amp = min(0.12, 0.04 + 0.5 * k)
        pulses = [f"if(gte(t,{t + 0.10:.9f}),{amp:.3f}*exp(-25*(t-{t + 0.10:.9f})),0)"
                  for t in _event_times(shot)]
        expr = pulses[0] if len(pulses) == 1 else "max(" + ",".join(pulses) + ")"
        f.append(f"eq=brightness='{expr}':eval=frame:enable={gate}")
    k = e.get("spin_motion")
    if k and gate:
        # fix44 spin: tiny rotation pulse after the kill
        # (<=~1.7deg), pre-scaled so corners never show black.
        amp = min(0.03, 0.12 * k)
        pulses = [f"if(between(t,{t + 0.10:.9f},{t + 0.55:.9f}),"
                  f"sin(PI*(t-{t + 0.10:.9f})/0.45),0)"
                  for t in _event_times(shot)]
        pulse = pulses[0] if len(pulses) == 1 else \
            "max(" + ",".join(pulses) + ")"
        f.append(f"scale=w='{w}*1.08':h='{h}*1.08':flags=lanczos,"
                 f"rotate=a='{amp:.4f}*{pulse}':ow=iw:oh=ih,"
                 f"crop={w}:{h}:x='(iw-ow)/2':y='(ih-oh)/2',"
                 "setsar=1,format=yuv420p")
    k = e.get("film_burn")
    if k and gate:
        # fix44 film burn / light leak pulse: warm lift decaying
        # after the kill, capped like flash (never orange wash).
        amp = min(0.10, 0.03 + 0.35 * k)
        pulses = [f"if(gte(t,{t + 0.10:.9f}),"
                  f"{amp:.3f}*exp(-6*(t-{t + 0.10:.9f})),0)"
                  for t in _event_times(shot)]
        expr = pulses[0] if len(pulses) == 1 else \
            "max(" + ",".join(pulses) + ")"
        # colorbalance expressions have no `t`; eq does.
        f.append(f"eq=brightness='{expr}*0.6'"
                 f":saturation='1+{expr}*1.5':eval=frame:enable={gate}")
    k = e.get("wiggle")
    if k:
        # fix44 wiggle: gentle handheld sway, whole shot, small
        # amplitude so it never fights camera smoothness.
        amp = 1.0 + 3.0 * k
        f.append(f"crop=w=iw*0.99:h=ih*0.99:"
                 f"x='(iw-ow)/2+sin(2*PI*t*1.7)*{amp:.2f}':"
                 f"y='(ih-oh)/2+cos(2*PI*t*1.3)*{amp * 0.6:.2f}',"
                 f"scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p")
    k = e.get("focus_blur")
    if k:
        # DOF-style softening only in the aftermath (from 1.0s after
        # the last event): blurring the whole shot hid the kill.
        # True subject-sharp DOF needs segmentation, which the plain
        # FFmpeg chain cannot do; this is the honest approximation.
        sigma = 1.0 + 8.0 * k
        times = _event_times(shot)
        enable = (f":enable='gt(t,{max(times) + 1.0:.3f})'"
                  if times else "")
        f.append(f"scale=iw/2:ih/2:flags=bilinear,gblur=sigma={sigma:.2f}:steps=1{enable},scale={w}:{h}:flags=bilinear,setsar=1,format=yuv420p")
    k = e.get("vignette_fx")
    if k:
        # Measured with FFmpeg: vignette angle is NOT a strength
        # knob that decreases -- larger angle is far stronger
        # (corner brightness on white: 0.4->186, 0.628->112,
        # 1.0->15, 1.3->0).  The old 1.05-0.45k put auto shots
        # (k~0.1-0.2) at angle ~0.96-1.0, i.e. near-black
        # corners (Aimin 2026-12-11: too dark).  0.30+0.25k is
        # monotonic in k and stays a faint edge darkening.
        # Manual-only now; capped faint.  fix53b: cap halved
        # 0.18 -> 0.10 (2113 corners/centre 0.69-0.77; even a
        # manual vignette must not sink the corners).  The auto
        # look brightens edges with haze instead.
        # fix56: cap 0.10 -> 0.06 (vignette ~18% guidance;
        # 0153 corners were already at half centre brightness,
        # a manual vignette must not sink them further).
        f.append(f"vignette=angle={min(0.06, 0.3 * k):.3f}")
    k = e.get("glint")
    if k:
        # Sharpening only; the old contrast/brightness boost
        # fought the unified grade.
        f.append(f"unsharp=lx=5:ly=5:la={0.2 + 0.6 * k:.3f}")
    k = e.get("vr_light_leak")
    if k:
        # Whole shot (design section 3.3 table): Trial gates this one
        # on events, but the design lists it as whole-shot, and the
        # design is authoritative here.
        # Capped hard (Aimin 2026-12-11: full-frame orange).  The
        # old mix 0.10+0.28k tinted the whole shot orange; keep
        # only a faint warm wash.
        f.append(f"colorize=hue=28:saturation=0.85:lightness=0.62:mix={0.03 + 0.07 * k:.3f}")
    k = e.get("bars")
    if k and not (w < h):
        # Cinema bars are meaningless in 9:16 (design section 4.5):
        # a vertical frame has no top/bottom black bars to add. The
        # drop is recorded by render_checked ("bars_disabled_vertical");
        # the production is not stopped.
        bh = 0.12 * k
        f.append(f"drawbox=x=0:y=0:w=iw:h=ih*{bh:.3f}:color=black:t=fill")
        f.append(f"drawbox=x=0:y=ih-ih*{bh:.3f}:w=iw:h=ih*{bh:.3f}:color=black:t=fill")
    return f



def _ass_time(seconds):
    seconds=max(0.0,float(seconds))
    hours=int(seconds//3600); minutes=int(seconds%3600//60)
    sec_value=seconds%60
    return f"{hours}:{minutes:02d}:{sec_value:05.2f}"


def _ass_font_family(fontfile):
    name=Path(str(fontfile)).name.casefold()
    if "meiryo" in name:
        return "Meiryo"
    if "yugoth" in name:
        return "Yu Gothic"
    if "msgothic" in name:
        return "MS Gothic"
    if "dejavu" in name:
        return "DejaVu Sans"
    return "sans-serif"


def ass_callout_document(text, shot, size, scale=1.0, fontfile=None):
    """ASS document for one big animated kill callout.

    Small name-plate callout (2026-12-12 rebuild, lolnam style):
    wide letter spacing, fade in/out only -- no pop, no slide.
    Starts at the kill anchor and is gone after 1.2s.

    fix56: bottom-centre, not bottom-left (0153: the label sat
    on the chat/HUD corner and never connected to the victim;
    external proposals to abolish it were not approved by
    Aimin, so it shrinks a step instead -- 6.8% of frame height
    at scale 1.0, centred under the action where the eye
    already is, with its outline/box keeping it readable).
    """
    anchor=shot.get("anchor_output")
    start=(anchor-shot["output_start"])/FPS if anchor is not None else 0.0
    width,height=size
    fontsize=max(16,int(height*0.068*max(0.5,min(1.25,float(scale)))))
    if width<height:
        # Vertical safe zone: above the bottom 24%, centred.
        x=width//2; y=int(height*0.74)
    else:
        x=width//2; y=height-max(40,int(height*0.05))
    safe=(str(text).replace("\\","").replace("{","")
          .replace("}","").replace("\n"," ")[:40])
    family=_ass_font_family(fontfile) if fontfile else "sans-serif"
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        f"Style: Callout,{family},{fontsize},&H00FFFFFF,&H000000FF,"
        "&H00000000,&H73000000,-1,0,0,0,100,100,6,0,1,4,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
        f"Dialogue: 0,{_ass_time(start)},{_ass_time(start+1.2)},"
        f"Callout,,0,0,0,,{{\\an2\\pos({x},{y})"
        f"\\fad(250,300)}}{safe}\n")


# fix36-E LUT grading (research/gpu-effects-apps.md 4.6): when a
# .cube LUT is present it replaces the eq/curves/colorbalance
# unified grade below (lolnam-style LUT grading); when none is
# present -- the default, nothing is bundled -- the filter string
# is byte-identical to before.  Discovery, in order: the
# MONTAGE_GRADE_LUT environment variable, grade.cube beside the
# app root, lut/grade.cube under it.  A missing/invalid LUT never
# stops production: it falls back to the unified grade.
_GRADE_LUT_ENV="MONTAGE_GRADE_LUT"
_GRADE_LUT_MAX_BYTES=16*1024*1024


def _grade_lut_candidates():
    candidates=[]
    env=os.environ.get(_GRADE_LUT_ENV,"").strip()
    if env:
        candidates.append(Path(env).expanduser())
    root=Path(__file__).resolve().parent.parent
    candidates += [root/"grade.cube", root/"lut"/"grade.cube"]
    return candidates


@lru_cache(maxsize=8)
def _valid_cube_lut(path, mtime_ns, size_bytes):
    """True for a plausible .cube 3D LUT (bounded, right shape)."""
    try:
        if size_bytes<=0 or size_bytes>_GRADE_LUT_MAX_BYTES:
            return False
        if any(ch in path for ch in ",;[]\n\r"):
            return False
        lut_size=None
        data_lines=0
        with open(path,encoding="utf-8",errors="strict") as handle:
            for line in handle:
                stripped=line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("LUT_3D_SIZE"):
                    parts=stripped.split()
                    if len(parts)!=2:
                        return False
                    lut_size=int(parts[1])
                    if not 2<=lut_size<=64:
                        return False
                    continue
                if stripped[0].isalpha() or stripped[0]=="_":
                    continue  # TITLE / DOMAIN_* / LUT_1D_SIZE etc.
                parts=stripped.split()
                if len(parts)!=3:
                    return False
                values=[float(part) for part in parts]
                if not all(math.isfinite(v) and -0.5<=v<=1.5
                           for v in values):
                    return False
                data_lines+=1
                if lut_size is not None and data_lines>lut_size**3:
                    return False
        return lut_size is not None and data_lines==lut_size**3
    except (OSError,ValueError,UnicodeDecodeError):
        return False


def find_grade_lut(explicit=None):
    """Path of the LUT to use, or None for the unified grade.

    ``explicit``: a path to use if valid, "" to force the unified
    grade, None to discover (env / grade.cube / lut/grade.cube).
    Never raises."""
    if explicit is not None:
        candidates=[Path(explicit).expanduser()] if str(explicit).strip() else []
    else:
        candidates=_grade_lut_candidates()
    for candidate in candidates:
        try:
            if candidate.suffix.lower()!=".cube" \
                    or not candidate.is_file() or candidate.is_symlink():
                continue
            resolved=candidate.resolve(strict=True)
            stat=resolved.stat()
        except OSError:
            continue
        if _valid_cube_lut(str(resolved),stat.st_mtime_ns,stat.st_size):
            return str(resolved)
    return None


# fix40 LUT preset directions (lolnam warm/greencut/sun idea;
# values are our own, no bundled LUT): warm = current unified
# grade, greencut = tame the map's dominant green, sun =
# brighter warm highlights like sunlight.
GRADE_LUT_PRESETS=("warm","greencut","sun")


def _lut_preset_rgb(rgb, preset):
    """One RGB triple through a preset direction (0..1 in/out)."""
    # curves lift/roll-off shared by all presets; fix56 shadow
    # floor 0.045 (no crushed blacks, p5 target 10-20/255)
    rgb=[0.045+0.915*(v**1.04) for v in rgb]
    if preset=="greencut":
        excess=max(0.0,rgb[1]-max(rgb[0],rgb[2]))
        rgb=[rgb[0]*1.05+0.005,rgb[1]-0.30*excess,rgb[2]*0.92-0.003]
        saturation=0.84
    elif preset=="sun":
        luma=0.299*rgb[0]+0.587*rgb[1]+0.114*rgb[2]
        glow=max(0.0,luma-0.45)
        rgb=[rgb[0]*1.07+0.07*glow,rgb[1]*1.02+0.035*glow,
             rgb[2]*0.88-0.05*glow]
        saturation=0.86
    else:  # warm: fix56 unified grade approximation
        rgb=[rgb[0]*1.045+0.003,rgb[1]*0.995,rgb[2]*0.93-0.003]
        saturation=0.84  # fix56 mirror of UNIFIED_GRADE
    luma=0.299*rgb[0]+0.587*rgb[1]+0.114*rgb[2]
    return [luma+(v-luma)*saturation for v in rgb]


def write_grade_lut(path, size=17, preset="warm"):
    """Write a .cube approximating a grade preset (create-only).

    ``preset`` is one of GRADE_LUT_PRESETS (warm / greencut /
    sun, our own values; nothing is bundled or used
    automatically).  Place the result at grade.cube /
    lut/grade.cube, or point MONTAGE_GRADE_LUT at it."""
    if preset not in GRADE_LUT_PRESETS:
        raise media.MediaError(
            "LUTプリセットは warm / greencut / sun から選んでください")
    if type(size) is not int or not 2<=size<=64:
        raise media.MediaError("LUTサイズは2〜64の整数で指定してください")
    out=Path(path).expanduser()
    if out.suffix.lower()!=".cube" or out.exists() or out.is_symlink() \
            or not out.parent.is_dir():
        raise media.MediaError("新規 .cube 出力先を指定してください（上書き禁止）")
    lines=[f'TITLE "montage {preset} grade (approx)"',
           f"LUT_3D_SIZE {size}",
           "DOMAIN_MIN 0.0 0.0 0.0",
           "DOMAIN_MAX 1.0 1.0 1.0"]
    # .cube order: red varies fastest, then green, then blue.
    for blue_i in range(size):
        for green_i in range(size):
            for red_i in range(size):
                rgb=[red_i/(size-1),green_i/(size-1),blue_i/(size-1)]
                rgb=_lut_preset_rgb(rgb,preset)
                lines.append(" ".join(
                    f"{min(1.0,max(0.0,v)):.6f}" for v in rgb))
    out.write_text("\n".join(lines)+"\n",encoding="ascii")
    return str(out)


def _lut3d_filter(lut_path):
    escaped=(lut_path.replace("\\","/").replace(":","\\:")
             .replace("'","\\'"))
    return f"lut3d=file='{escaped}':interp=tetrahedral"


@lru_cache(maxsize=8)
def _ffmpeg_has_filter(ffmpeg, name):
    try:
        result=media.call([ffmpeg,"-hide_banner","-filters"],timeout=30)
        text=result.stdout.decode("utf-8","replace")
        return any(line.split()[1:2]==[name]
                   for line in text.splitlines() if line.split())
    except Exception:
        return False


def effect_filter(style,shot,*,fontfile=None,size=(1920,1080),ass_path=None,
                  lut_path=None,ffmpeg=None):
    if not isinstance(shot,dict) or type(shot.get("output_start")) is not int \
            or type(shot.get("output_end")) is not int \
            or shot["output_end"]<=shot["output_start"]:
        raise media.MediaError("ショットの区間が不正です")
    if (not isinstance(size,(tuple,list)) or len(size)!=2
            or any(type(v) is not int or v<=0 for v in size)):
        raise media.MediaError("描画サイズが不正です")
    if fontfile is not None and (not isinstance(fontfile,(str,os.PathLike))
                                 or not str(fontfile).strip()):
        raise media.MediaError("フォントのパスが空です")
    settings=validate_style(style)
    grade,accent=settings["grade"],settings["accent"]
    name=settings["style"]
    # No time remapping, flashing, shake, arbitrary expressions from model,
    # or unsupported generation of skill coordinates. A soft single light
    # pulse at the anchor and at most two-frame trailing motion.
    # Unified grade (2026-12-12 rebuild, lolnam/janetto measured):
    # saturation DOWN to 0.85 (was boosted twice to ~1.2), warm
    # balance, lifted blacks, rolled-off highlights, no hue
    # rotation.  Same chain on every scene and mode so recording
    # and 3D footage match; the direction "grade" only nudges
    # contrast a little.
    # fix36-E: a present .cube LUT replaces this unified grade
    # (only the direction contrast nudge stays); no LUT, or an
    # invalid one, keeps the exact chain below.
    lut=find_grade_lut(lut_path)
    if lut:
        vf=(f"eq=contrast={1.0+.04*grade:.6f},"
            +_lut3d_filter(lut))
    else:
        # fix56 grade (mirror of presentation.UNIFIED_GRADE;
        # measured on synthetic frames): neutral R/B ~1.15,
        # blue-snow ~0.92, green/yellow saturation down roughly
        # a third, red/magenta subject hues up, shadow floor
        # 0.045 (no crushed blacks), mean luma lifted toward
        # the 95+-10 target.  huesaturation needs a newer
        # FFmpeg; when the caller passes the ffmpeg path and
        # the filter is absent the selective step is skipped
        # rather than failing the whole render (the eq/curves/
        # colorbalance core still applies).
        vf=(f"eq=contrast={1.06+.04*grade:.6f}:saturation=0.84"
            ":brightness=0.015"
            ",curves=all='0/0.045 0.25/0.255 0.5/0.53 0.75/0.785 1/0.99'"
            ",colorbalance=rs=0.03:gs=-0.01:bs=-0.04"
            ":rm=0.10:gm=-0.015:bm=-0.12"
            ":rh=0.05:gh=-0.01:bh=-0.05")
        if ffmpeg is None or _ffmpeg_has_filter(ffmpeg,
                                                "huesaturation"):
            vf+=(",huesaturation=colors=g+y:saturation=-0.7"
                 ",huesaturation=colors=g+y:saturation=-0.7"
                 ",huesaturation=colors=r+m:saturation=0.15")
    # fix64 impact envelope fragments (presentation.py): one
    # shared hill drives eq / zoom / glow pulse / vignette.
    # Computed before the direction accent so a present impact
    # eq can replace the accent's triangular brightness pulse
    # instead of stacking on the same moment.  An old plan
    # without impact yields all-empty fragments and the chain
    # below stays byte-identical to before.
    pres=settings.get("presentation") or {}
    frag=impact_filter_fragments(
        pres.get("impact"),_event_times(shot),size=size,
        glow_boost=(pres.get("glow") or {}).get("kill_boost"))
    if name!="clean" and accent>0:
        t=(shot["anchor_output"]-shot["output_start"])/FPS
        if not frag["eq"]:
            vf+=f",eq=brightness='{.045*accent:.6f}*max(0,1-abs(t-{t:.9f})/0.16)':eval=frame"
    if name=="cinematic":
        vf+=",unsharp=5:5:0.18:5:5:0.0"
    if name=="impact" and accent>0:
        # Tiny temporal blend after impact, not an inferred object trail.
        vf+=f",tmix=frames=2:weights='1 4':enable='between(t,{t+.04:.9f},{t+.16:.9f})'"
    # Adopted effects (design section 3.3) go AFTER the existing
    # chain, in Trial EFFECT_ORDER. With no "effects" key the string
    # below is empty and the result is byte-identical to before.
    extra=_effect_filters(settings.get("effects",{}),shot,size)
    if extra:
        vf+=","+",".join(extra)
    # fix64: impact eq right after the adopted effects and
    # before the glow split, so the glow source is boosted too.
    if frag["eq"]:
        vf+=","+frag["eq"]
    # Presentation vocabulary (auto mode, presentation.py).  The
    # unified grade is already in the base chain above; the
    # recorded pres["grade"] is not applied a second time.
    beat=pres.get("beat_motion")
    if frag["zoom"]:
        # fix64: the impact zoom punch replaces the beat_motion
        # Gaussian zoom -- never stack two scale/crop punches.
        vf+=","+frag["zoom"]
    elif beat and _event_times(shot):
        # fix56 kill zoom (perfect-10: in over 120-220ms, no
        # abrupt punch, no abrupt stop).  The old exp(-5*mod)
        # pulse jumped to full zoom in one frame at the phase
        # boundary and repeated every beat; a Gaussian bump
        # centred on each kill rises from ~2% at kill-150ms to
        # full at the kill and eases back out symmetrically.
        pulses=[f"exp(-pow((t-{t:.4f})/0.075,2))"
                for t in _event_times(shot)]
        pulse=(pulses[0] if len(pulses)==1 else
               "max("+",".join(pulses)+")")
        zoom=min(0.05,beat["zoom"])  # fix54 kill landing punch
        vf+=(f",scale=w='{size[0]}*(1+{zoom:.4f}*{pulse})'"
             f":h='{size[1]}*(1+{zoom:.4f}*{pulse})':eval=frame,setsar=1,format=yuv420p"
             f",crop={size[0]}:{size[1]}:x='(iw-ow)/2':y='(ih-oh)/2'")
    # fix56 landing shake (perfect-10: ~10px, 140ms decay at
    # impact, paired with the hit-stop slow / kill zoom -- not
    # stacked on shots where neither landing accent was chosen,
    # and never the old continuous motion-camera shake).  The
    # 1.5% crop margin (14px at 1080p) always covers the offset,
    # so no black edge can appear.
    if pres and (pres.get("speed") or pres.get("beat_motion")) \
            and _event_times(shot):
        amp=10.0*size[1]/1080
        terms_x=[];terms_y=[]
        for t in _event_times(shot):
            gate=f"between(t,{t:.4f},{t+0.14:.4f})"
            decay=f"exp(-max(0,t-{t:.4f})/0.045)*{gate}"
            terms_x.append(
                f"sin(2*PI*19*(t-{t:.4f}))*{amp:.2f}*{decay}")
            terms_y.append(
                f"cos(2*PI*17*(t-{t:.4f}))*{amp*0.6:.2f}*{decay}")
        vf+=(f",crop=w=iw*0.985:h=ih*0.985"
             f":x='(iw-ow)/2+{'+'.join(terms_x)}'"
             f":y='(ih-oh)/2+{'+'.join(terms_y)}'"
             f",scale={size[0]}:{size[1]}:flags=lanczos"
             f",setsar=1,format=yuv420p")
    # Highlight glow + bright haze (2026-12-12 rebuild): blurred
    # highlights screen-blended at low opacity, a little stronger
    # just after the kill and decaying; haze brightens the frame
    # edges (vignette backward) where the old look darkened them.
    # format=gbrp keeps blend planes aligned (yuv blend shifts
    # colours, measured).  Applied before the finale fade so the
    # fade still reaches black.
    glow=pres.get("glow")
    if glow:
        sigma=max(4.0,16.0*size[1]/1080)
        boost=glow["kill_boost"]; decay=glow["decay_seconds"]
        pulses=[f"if(gte(t,{t+0.10:.9f}),{boost:.4f}*"
                f"exp(-(t-{t+0.10:.9f})/{decay/3:.4f}),0)"
                for t in _event_times(shot)]
        pulse=(pulses[0] if len(pulses)==1 else
               "max("+",".join(pulses)+")") if pulses else "0"
        # fix64: the smooth impact hill replaces the old
        # kill+0.10s step-decay glow pulse (peaks ON the
        # moment, same envelope as eq/zoom/vignette).
        if frag["glow_pulse"]:
            pulse=frag["glow_pulse"]
        # fix56: corner lift strengthened (0153 corners at half
        # centre brightness); haze 0.15 -> angle 0.407.
        # fix63: the glow branch runs at half resolution
        # (sigma halved with it).  The branch is a sigma-16
        # blur of thresholded highlights screen-blended at
        # ~0.05 opacity -- it carries no detail a half-res
        # pass can lose -- while full-res gblur+curves in
        # gbrp was one of the heaviest CPU stages in every
        # segment.  The base picture stays full-res untouched.
        vf+=(f",vignette=angle={min(0.60,0.38*glow['haze']/0.14):.3f}:mode=backward"
             ",format=gbrp,split[glowbase][glowsrc];"
             "[glowsrc]scale=iw/2:ih/2:flags=bilinear"
             ",curves=all='0/0 0.6/0 1/1'"
             f",gblur=sigma={sigma/2:.1f}"
             f",eq=brightness='{pulse}':eval=frame"
             f",scale={size[0]}:{size[1]}:flags=bilinear[glowmix];"
             f"[glowbase][glowmix]blend=all_mode=screen"
             f":all_opacity={glow['base']:.4f},format=yuv420p")
    # Transition variety (Aimin 2026-12-11: same expression every
    # scene is monotonous): deterministic per-shot fades.  Only when
    # effects are in play (auto mode) or on the finale tail, so the
    # clean/manual path stays byte-identical.  The finale gets the
    # long janetto-style ease-out fade; other shots cycle
    # cut / dip / fade-out.  Fades live at the shot edges and never
    # cover the kill moment in the middle.
    if shot.get("finale_tail"):
        # Finale pull-back (Aimin 2026-12-12): after the last
        # kill, dolly/zoom out through the linger and fade out.
        # The 3D finale does this with real camera distance
        # (planner keyframe zoom -12); on recording footage this
        # smooth scale-down to 86% with black padding is the
        # substitute.  Starts 1s after the anchor so the kill
        # itself stays full-frame.
        n_frames = shot["output_end"] - shot["output_start"]
        anchor = shot.get("anchor_output")
        t_anchor = ((anchor - shot["output_start"]) / FPS
                    if isinstance(anchor, int) else n_frames / FPS - 3.0)
        # fix56: hold the afterglow first (pull-back starts
        # 0.45s after the anchor, not 1.0s, so a short finale
        # tail still reads as a linger), shrink less (5%) and
        # pad with a lighter fog colour -- the old 8% shrink on
        # near-black padding was half of the finale's crushed
        # corners (vignette+fade double-darkening).
        t0 = max(0.0, t_anchor + 0.45)
        dur = max(0.5, n_frames / FPS - t0)
        prog = f"clip((t-{t0:.4f})/{dur:.4f},0,1)"
        smooth = f"({prog}*{prog}*(3-2*{prog}))"
        # fix33: do NOT feed the per-frame shrinking scale into
        # pad -- some FFmpeg builds abort with "Frame size or
        # format changed without filter graph reinitialization"
        # (Parsed_pad, PC 2026-12-12).  Overlay the shrinking
        # foreground on a fixed-size black canvas instead; the
        # only pad left sits behind an exact-size scale with
        # SAR/format pinned, so its input never changes.
        vf += (f",setsar=1,format=yuv420p,split[finbg][finfg];"
               f"[finbg]scale={size[0]}:{size[1]},setsar=1,format=yuv420p,"
               f"pad={size[0]}:{size[1]}:(ow-iw)/2:(oh-ih)/2:black:eval=frame,"
               f"setsar=1,format=yuv420p,"
               f"drawbox=x=0:y=0:w=iw:h=ih:color=0x3a3a42:t=fill[finblack];"  # fix56 lighter fog pad
               f"[finfg]scale=w='trunc({size[0]}*(1-0.05*{smooth})/2)*2'"
               f":h='trunc({size[1]}*(1-0.05*{smooth})/2)*2':eval=frame,"
               f"setsar=1,format=yuv420p[finshrunk];"
               f"[finblack][finshrunk]overlay=x='(W-w)/2':y='(H-h)/2'"
               f":eval=frame,setsar=1,format=yuv420p")
    # fix64: peak-only impact vignette after the glow/haze
    # (and after the finale pull-back, so it stays frame-fixed
    # instead of shrinking with the foreground) and before the
    # finale fade / edge dips below.
    if frag["vignette"]:
        vf+=","+frag["vignette"]
    if extra or shot.get("finale_tail"):
        n_frames = shot["output_end"] - shot["output_start"]
        if shot.get("finale_tail") and n_frames > 60:
            # fix56 afterglow: the fade never starts until
            # FINALE_AFTERGLOW_FRAMES (0.4s) after the last kill
            # (0153/Claude: the final kill was crushed by the
            # fade, which began ~0.3s after it on a 1.5s tail).
            # The fade shortens to fit what remains; picture and
            # the music fade share the window
            # (_finale_fade_window).  Depth cap -0.16 -> -0.12
            # so vignette+haze+fade no longer double-darken the
            # finale corners to near-black.
            fade_start, fade_frames = _finale_fade_window(
                shot, n_frames)
            if fade_frames > 0:
                vf += (f",eq=brightness='-0.12*clip((t-"
                       f"{fade_start/FPS:.4f})/"
                       f"{fade_frames/FPS:.4f},0,1)':eval=frame")
        else:
            try:
                scene_index = int(str(shot.get("shot_id", "")).split("-")[-1]) - 1
            except ValueError:
                scene_index = 0
            # fix36-B: edge dips lengthened 9/12 -> 18 frames
            # (0.30s) so a scene eases into the next instead of
            # blinking through black under the xfade dissolve.
            cycle = scene_index % 3
            # fix38: partial fog dips (brightness -0.22 max),
            # never fade to black -- stacked with the xfade
            # these made the near-black frame at ~9s (19:00).
            dip_in = "-0.16*max(0,1-t/0.3)"
            dip_out = (f"-0.16*max(0,(t-{(n_frames-18)/FPS:.4f})"
                       f"/0.3)")
            if cycle == 1 and n_frames > 36:
                vf += (f",eq=brightness='min({dip_in},{dip_out})'"
                       f":eval=frame")
            elif cycle == 2 and n_frames > 36:
                vf += f",eq=brightness='{dip_out}':eval=frame"
    # Kill callout: small name-plate, bottom-centre (fix56),
    # fade only (2026-12-12 rebuild).  fontfile=None means no
    # font was found: the callout is skipped, never a
    # production stop.
    if settings.get("callout") and ass_path:
        fontsdir=str(Path(str(fontfile)).parent) if fontfile else "."
        vf+=(f",subtitles=filename='{_esc_font(ass_path)}'"
             f":fontsdir='{_esc_font(fontsdir)}'")
    elif settings.get("callout") and fontfile:
        text=callout_text(shot)
        anchor=shot.get("anchor_output")
        if text and anchor is not None:
            t=(anchor-shot["output_start"])/FPS
            anim=(settings.get("presentation") or {}).get("callout") or {}
            scale=max(0.5,min(1.25,float(anim.get("scale",1.0))))
            fontsize=max(16,int(size[1]*0.068*scale))  # fix56 centred, a step smaller
            if size[0]<size[1]:
                pos=f"x=(w-tw)/2:y={int(size[1]*0.74)}-th"
            else:
                pos=f"x=(w-tw)/2:y=h-th-{max(40,int(size[1]*0.05))}"
            vf+=(f",drawtext=fontfile='{_esc_font(fontfile)}':text='{text}'"
                 f":fontsize={fontsize}:fontcolor=white:borderw=4"
                 f":bordercolor=black:{pos}"
                 f":alpha='if(lt(t,{t+0.25:.3f}),(t-{t:.3f})/0.25,"
                 f"if(lt(t,{t+0.9:.3f}),1,"
                 f"max(0,1-(t-{t+0.9:.3f})/0.3)))'"
                 f":enable='between(t,{t:.3f},{t+1.2:.3f})'"
                 f":box=1:boxcolor=black@0.45:boxborderw=10")
    return vf


def _capture_offset(value):
    """Recorder head overhead to seek off the filmed MP4 (0..1s)."""
    try:
        offset=float(value)
    except (TypeError,ValueError) as exc:
        raise media.MediaError("撮影映像のオフセットが不正です") from exc
    if not 0<=offset<=1:
        raise media.MediaError("撮影映像のオフセットが範囲外です（0〜1秒）")
    return offset


def _speed_points(style, n):
    """Validated speed-ramp breakpoints for this segment, or None.

    The map must cover exactly [0, n] on both axes (kill frame and
    endpoints fixed); anything else is ignored rather than warping
    the shot length or the beat alignment."""
    pres = (validate_style(style).get("presentation") or {})
    speed = pres.get("speed") or {}
    points = speed.get("breakpoints")
    if not points or points[0] != [0, 0] or points[-1] != [n, n]:
        return None
    return points


#: fix49 duplicate-frame repair threshold (same 5% as take QA).
DUPLICATE_REPAIR_RATIO = 0.05


def _dedupe_blend_chain(duplicate_ratio, n, interpolate=True):
    """Filter chain repairing a freeze-jump filmed take, or "".

    1714: takes measured 27-75% duplicate frames with 21-28
    frame freezes then jumps (capture frame starvation; frame
    COUNT was fine).  A retake did not fix it.  mpdecimate drops
    the near-identical frames keeping their timestamps, then
    minterpolate blend fills the gaps at 60fps, turning
    freeze-jump into a glide.  Only applied when the take QA
    measured over DUPLICATE_REPAIR_RATIO, so clean takes keep
    the exact previous graph (no blend ghosting)."""
    try:
        ratio = float(duplicate_ratio)
    except (TypeError, ValueError):
        return ""
    if not interpolate or ratio <= DUPLICATE_REPAIR_RATIO:
        return ""
    return (",mpdecimate,setpts=PTS-STARTPTS,"
            "minterpolate=fps=60:mi_mode=blend:scd=none,"
            "setpts=N/(60*TB),"
            "tpad=stop_mode=clone:stop_duration=1,"
            f"trim=end_frame={int(n)},setpts=PTS-STARTPTS")


def _warp_video(label, points, tag, interpolate=True):
    """Filter fragment time-warping [label] (n frames) per points.

    Each piece is trimmed by SOURCE frames, retimed to its output
    length and resampled to 60fps; pieces concat to exactly n
    frames.  Output label [tag].

    fix36-B: resampling is blend interpolation, not fps=60
    nearest-frame duplication.  A 0.4x slow piece under fps=60
    repeats frames 2-3x unevenly (measured duplicate_ratio
    0.70, acceleration median 3.37 on a synthetic pan) and reads
    as judder -- the camera "がくがく" Aimin reported in slow
    sections.  minterpolate mi_mode=blend crossfades between
    source frames at the retimed positions (duplicate_ratio
    0.23, acceleration median 0.10 measured), so slow motion
    glides; sped-up pieces blend instead of dropping hard.
    mci (motion-compensated) was measured far slower for no
    gain here.  interpolate=False (no minterpolate filter in
    the FFmpeg build) keeps the old fps=60 resample."""
    pieces = len(points) - 1
    if pieces == 1:
        return f"[{label}]null[{tag}];"
    # setpts renumbers by frame count: minterpolate's output
    # timestamps otherwise let trim=end_frame pass extra frames
    # (measured 124 instead of 120 on a synthetic warp).
    resample = ("minterpolate=fps=60:mi_mode=blend:scd=none,"  # fix38: never duplicate on scene-change detect
                "setpts=N/(60*TB)"
                if interpolate else "fps=60")
    # fix63: an exactly-1.0x piece needs no interpolation at
    # all -- blend at the source frame times returns the
    # source frames, so fps=60 is pixel-identical and skips
    # the heaviest CPU filter in the segment graph for that
    # piece.  (No GPU minterpolate exists in FFmpeg; this and
    # the duplicate-repair gate are the safe reductions.)
    labels = "".join(f"[{tag}s{i}]" for i in range(pieces))
    parts = [f"[{label}]split={pieces}{labels}"]
    total_src = points[-1][1]
    for i in range(pieces):
        out_len = points[i + 1][0] - points[i][0]
        src_len = points[i + 1][1] - points[i][1]
        # fix43 duplicate frames (0026: near-duplicate pairs every
        # 12 frames around the kill, every 48 on plateaus -- the
        # breakpoint spacing): each piece was retimed in isolation,
        # so minterpolate clamped to the piece's last source frame
        # for its final output frames.  Overlap neighbouring
        # pieces by 3 source frames and trim the retimed overlap
        # away, so boundary frames interpolate real neighbours.
        src_lo = max(0, points[i][1] - 3)
        src_hi = min(total_src, points[i + 1][1] + 3)
        lead_out = round((points[i][1] - src_lo)
                         * out_len / src_len)
        piece_resample="fps=60" if out_len==src_len else resample
        parts.append(
            f"[{tag}s{i}]trim=start_frame={src_lo}"
            f":end_frame={src_hi},setpts=PTS-STARTPTS,"
            f"setpts=PTS*{out_len / src_len:.6f},{piece_resample},"
            f"tpad=stop_mode=clone:stop_duration=1,"
            f"trim=start_frame={lead_out}"
            f":end_frame={lead_out + out_len},"
            f"setpts=PTS-STARTPTS[{tag}p{i}]")
    concat_in = "".join(f"[{tag}p{i}]" for i in range(pieces))
    parts.append(f"{concat_in}concat=n={pieces}:v=1:a=0[{tag}]")
    return ";".join(parts) + ";"


def _warp_audio(label, points, tag):
    """Audio twin of _warp_video: atrim by source seconds and
    atempo per piece, so game audio follows the picture and sync
    at the kill (a fixed point of the map) is preserved."""
    pieces = len(points) - 1
    if pieces == 1:
        return f"[{label}]anull[{tag}];"
    labels = "".join(f"[{tag}s{i}]" for i in range(pieces))
    parts = [f"[{label}]asplit={pieces}{labels}"]
    for i in range(pieces):
        out_len = (points[i + 1][0] - points[i][0]) / FPS
        src_len = (points[i + 1][1] - points[i][1]) / FPS
        tempo = src_len / out_len
        # atempo accepts 0.5..100 per instance; the fix56
        # hit-stop glide can reach ~0.22, whose square root is
        # still below 0.5, so chain as many instances as needed
        # for every factor to stay inside the accepted range.
        if tempo < 0.5 or tempo > 100.0:
            import math
            bound = 0.5 if tempo < 0.5 else 100.0
            count = max(2, math.ceil(
                math.log(tempo) / math.log(bound)))
            factor = tempo ** (1.0 / count)
            tempo_filter = ",".join(
                f"atempo={factor:.6f}" for _ in range(count))
        else:
            tempo_filter = f"atempo={tempo:.6f}"
        # fix56 hit-stop pieces can be 1-3 source frames long;
        # atempo/concat on such tiny pieces fails with
        # "Invalid data found when processing input" (measured).
        # Pad to 0.2s before atempo -- the trailing atrim cuts
        # back to exactly out_len, so sync is unchanged.
        parts.append(
            f"[{tag}s{i}]atrim=start={points[i][1] / FPS:.6f}"
            f":end={points[i + 1][1] / FPS:.6f},asetpts=PTS-STARTPTS,"
            f"apad=whole_dur=0.2,{tempo_filter},"
            f"aresample=48000:async=1:first_pts=0,"
            f"apad,atrim=duration={out_len:.6f},"
            f"asetpts=PTS-STARTPTS[{tag}p{i}]")
    concat_in = "".join(f"[{tag}p{i}]" for i in range(pieces))
    parts.append(f"{concat_in}concat=n={pieces}:v=0:a=1[{tag}]")
    return ";".join(parts) + ";"



# Post-capture stabilization (Aimin 2026-12-12: the 3D camera
# still jerks a little; fix36-B same day: still a bit jerky,
# make it as smooth as the replay itself, no discomfort,
# transitions included).  The filmed take is stabilized before
# it enters the segment graph: vidstab two-pass when the
# FFmpeg build has it, single-pass deshake otherwise, and the
# original take when neither is available or stabilization
# fails -- it must never stop a production.
#
# fix36-B strengthening, measured on a synthetic stepped take
# (camera position updated every 3 frames = API cadence, plus
# +-3px jitter; camera_diagnostics acceleration): smoothing
# 20 -> 40 (81-frame / 1.35s lowpass window; the janetto orbit
# is ~2.5deg/s, far slower than the window, so the intended
# move survives while the cadence steps are absorbed),
# detect accuracy 8 -> 15 (the filter default; 8 was needlessly
# coarse) with shakiness 6, and a 3-frame triangular tmix on
# the stabilized take only -- a standard motion-blur shutter
# that turns any residual step into a glide (measured
# acceleration p95 6.95 -> 0.90 at smoothing 30).  The
# recording footage is never tmixed, so gameplay stays as
# sharp as the replay; only the filmed 3D camera, whose
# cadence is the jerk source, gets the shutter.  maxshift caps
# the correction so a genuine fast move is not fought;
# optzoom=1 applies one small static zoom so no black borders
# appear (crop stays minimal).  The intermediate is CRF 12 so
# the extra encode does not visibly soften the take.  Draft
# previews skip it (timing check only).
# MONTAGE_STABILIZE=0 disables it.
STABILIZE_SMOOTHING=40
STABILIZE_MAXSHIFT=32
STABILIZE_TMIX_WEIGHTS="1 2 1"


def _stabilized_capture(capture,ffmpeg,dst,encoder="libx264",report=None):
    """(path, method) for a stabilized copy of the filmed take,
    or (None, reason) to use the original.  Never raises.

    fix35-A: with NVENC adopted the intermediate is GPU-decoded
    and NVENC-encoded with the adopted profile exactly as probed
    (no unprobed quality tweak); a GPU-decode failure retries
    with CPU decode, and no adopted profile falls back to the
    libx264 intermediate -- stabilization never stops a render.
    `report`, when given, records encoder/profile/gpu_decode."""
    # fix46 harsh review: camera already measures reversal 0;
    # vidstab+tmix cost a generation and softened the take.
    # Default OFF now; MONTAGE_STABILIZE=1 opts back in.
    if os.environ.get("MONTAGE_STABILIZE")!="1":
        return None,"disabled_default_fix46"
    out=Path(str(dst)+".stab.mp4")
    trf=Path(str(dst)+".stab.trf")
    nvenc_args=(media.nvenc_encode_args(ffmpeg)
                if encoder=="h264_nvenc" else None)
    gpu_decode=_gpu_decode_args("h264_nvenc" if nvenc_args else "libx264")
    if nvenc_args:
        encode=["-an",*nvenc_args,str(out)]
    else:
        encode=["-an","-c:v","libx264","-preset","veryfast","-crf","12",
                "-pix_fmt","yuv420p",str(out)]
    if report is not None:
        report.update({
            "encoder":"h264_nvenc" if nvenc_args else "libx264",
            "encoder_profile":(media.nvenc_profile_name(ffmpeg)
                               if nvenc_args else None),
            "gpu_decode":False})
    try:
        if _ffmpeg_has_filter(ffmpeg,"vidstabdetect") and \
                _ffmpeg_has_filter(ffmpeg,"vidstabtransform"):
            media.prepare_candidate(trf)
            media.prepare_candidate(out)
            _call_with_gpu_decode(
                [ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
                 *gpu_decode,
                 "-protocol_whitelist","file,pipe","-i",str(capture),
                 "-vf","vidstabdetect=result='"
                 +media.escape_filter_path(trf)
                 +"':shakiness=6:accuracy=15",
                 "-f","null","-"],None,
                gpu_decode=bool(gpu_decode),timeout=600)
            used=_call_with_gpu_decode(
                [ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
                 *gpu_decode,
                 "-protocol_whitelist","file,pipe","-i",str(capture),
                 "-vf","vidstabtransform=input='"
                 +media.escape_filter_path(trf)
                 +f"':smoothing={STABILIZE_SMOOTHING}"
                 f":maxshift={STABILIZE_MAXSHIFT}"
                 ":crop=keep:optzoom=1:interpol=bicubic"
                 f",tmix=frames=3:weights='{STABILIZE_TMIX_WEIGHTS}'"
                 ",setsar=1,format=yuv420p",
                 *encode],out,
                gpu_decode=bool(gpu_decode),timeout=600)
            if report is not None:
                report["gpu_decode"]=used
            media.verify_candidate(out)
            return out,"vidstab"
        if _ffmpeg_has_filter(ffmpeg,"deshake"):
            media.prepare_candidate(out)
            used=_call_with_gpu_decode(
                [ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
                 *gpu_decode,
                 "-protocol_whitelist","file,pipe","-i",str(capture),
                 "-vf","deshake=rx=24:ry=24:edge=mirror"
                 ":blocksize=16"
                 f",tmix=frames=3:weights='{STABILIZE_TMIX_WEIGHTS}'"
                 ",setsar=1,format=yuv420p",
                 *encode],out,
                gpu_decode=bool(gpu_decode),timeout=600)
            if report is not None:
                report["gpu_decode"]=used
            media.verify_candidate(out)
            return out,"deshake"
        return None,"no_stabilize_filter"
    except Exception as exc:
        return None,f"failed:{type(exc).__name__}"
    finally:
        trf.unlink(missing_ok=True)


def render_segment(source,shot,dst,ffmpeg,style,*,capture=None,capture_audio=None,capture_audio_offset=0.,capture_offset=0.,draft=False,encoder="libx264",fontfile=None,aspect=ASPECT_HORIZONTAL,progress_fraction=None,source_has_audio=True,ass_path=None,stabilize_report=None,decode_report=None,capture_duplicate_ratio=None,video_from_capture=False,capture_ranges=None):
    """Render one shot segment. Two paths:

    Recording path (source given): the recording is input [0] for video
    and game audio; `capture` (a filmed MP4) is overlaid only during
    the safe cutaway ranges (the existing behavior).

    Filming-only path (source is None, replay-only mode): there is no
    recording. `capture` (the filmed MP4) is the ONLY video input and
    `capture_audio` (the filmed native WAV) is the ONLY audio input;
    no cutaway overlay is applied -- the whole shot IS the filmed
    footage, whose camera plan is the footage. `capture_audio_offset`
    is the native audio offset (seconds, 0..3) recorded in the capture
    QA: the game audio inside the WAV starts that far into the file,
    so the WAV input is seeked by it to align audio with video.

    The filmed MP4 starts near the shot start; recorder head
    overhead (capture_offset, measured by validate_take as the mean
    event-sync delta) is seeked off so the filmed footage lines up
    with the recording underneath.  Without this the cutaway showed
    match time slightly behind the recording and the switch back
    repeated a slice of the same moment (Aimin 2026-12-11: 3D ->
    gameplay -> 3D must keep match time moving forward, never
    repeat).  Cutaway ranges and the protected recording range
    partition the shot, so with the offset removed the timeline is
    one continuous stretch of match time.

    fix64: `capture_ranges` explicitly sets the filmed-3D overlay
    ranges (multiangle contrast climax: recording opening /
    transition, 3D kill / finale); None derives the accent
    cutaway ranges as before, [] renders the recording alone.
    The recording branch keeps its original framing size either
    way (recording_crop_filter is a no-op at zoom 1.0).

    Draft preview (draft=True): same shots, same effects, same audio
    mix as the full render, but at 960x540 with ultrafast/CRF 28
    (NORMALIZE_DRAFT / ENCODE_DRAFT). The draft is a timing/composition
    check, not a quality judgement; draft=False (the default) is
    byte-identical to the previous behaviour.

    Progress: `progress_fraction`, when given, receives the FFmpeg
    encode fraction (0..1) for this segment; None keeps the previous
    blocking call with no progress stream.

    Encoder: `encoder` is "libx264" (default) or "h264_nvenc".
    Draft is always libx264, whatever `encoder` says (preview must not
    depend on a GPU; see ENCODE_DRAFT).  NVENC renders use the
    profile media's ladder adopted on this GPU plus GPU decode
    (-hwaccel cuda on video inputs, CPU-decode retry on failure;
    see GPU_DECODE_ARGS).  `decode_report`, when given, records
    encoder / encoder_profile / gpu_decode actually used.
    Returns the encoder actually used. The policy
    resolution (auto/nvenc/cpu) and the NVENC->libx264 retry live in
    render_checked, not here; this function renders with exactly the
    encoder it is given, and raises MediaError on an unknown one.

    Aspect: "16:9" (default) renders 1920x1080 (draft 960x540);
    "9:16" renders 1080x1920 (draft 540x960) through the fixed centre
    crop NORMALIZE_VERTICAL (design section 4.3). An unknown aspect
    raises MediaError. The kill callout moves into the OpenShorts safe
    zone for vertical (see effect_filter); cinema bars are skipped for
    vertical (see _effect_filters, recorded by render_checked).

    Effects: the style's "effects" (if any) are applied by
    effect_filter, at full size (1920x1080) or draft size (960x540).
    Kill callout (style "callout"): fontfile is the drawtext font to
    use; None (the default) resolves it via find_jp_font() when the
    style wants a callout, and skips the callout when no font exists
    (render_checked records that). Pass an explicit fontfile to force
    one (tests do this with DejaVu).
    """
    if encoder not in ("libx264","h264_nvenc"):
        raise media.MediaError("エンコーダの指定が不正です")
    if not isinstance(shot,dict) or type(shot.get("output_start")) is not int \
            or type(shot.get("output_end")) is not int:
        raise media.MediaError("ショットの区間が不正です")
    if source is not None and type(shot.get("source_start")) is not int:
        raise media.MediaError("ショットの素材区間が不正です")
    for label,value in (("撮影音声のオフセット",capture_audio_offset),
                        ("撮影映像のオフセット",capture_offset)):
        media._finite_number(value,label)
    if not ffmpeg or (isinstance(ffmpeg,str) and not ffmpeg.strip()):
        raise media.MediaError("FFmpeg が指定されていません")
    # fix26-8: a stale candidate at dst must never be adopted by
    # the -n render below; delete it first, verify after.
    dst=media.prepare_candidate(dst)
    if draft:
        # Draft: libx264 always (ENCODE_DRAFT comment) -- no probe,
        # no GPU decode, whatever encoder was requested.
        encoder="libx264"
    normalize=_normalize_for(draft,aspect)
    # fix35-A: adopted ladder profile, not the fixed ENCODE_NVENC
    # head (rejected on Pascal).  Raises MediaError when nothing
    # was adopted; render_checked retries that with libx264.
    encode=(ENCODE_DRAFT if draft else
            _nvenc_segment_encode(ffmpeg) if encoder=="h264_nvenc"
            else ENCODE)
    size=_size_for(draft,aspect)
    font=(fontfile if fontfile is not None
          else (find_jp_font() if validate_style(style).get("callout") else None))
    if ass_path is None and validate_style(style).get("callout") and font \
            and callout_text(shot) and _ffmpeg_has_filter(ffmpeg,"subtitles"):
        # Build the ASS callout beside the segment candidate and
        # recurse once with it; the file is removed afterwards.
        # Any failure here falls through to drawtext below.
        try:
            ass_candidate=Path(str(dst)+".callout.ass")
            media.prepare_candidate(ass_candidate)
            anim=(validate_style(style).get("presentation") or {}).get("callout") or {}
            ass_candidate.write_text(
                ass_callout_document(callout_text(shot),shot,
                                     _size_for(draft,aspect),
                                     anim.get("scale",1.0),font),
                encoding="utf-8")
            try:
                return render_segment(
                    source,shot,dst,ffmpeg,style,capture=capture,
                    capture_audio=capture_audio,
                    capture_audio_offset=capture_audio_offset,
                    capture_offset=capture_offset,draft=draft,
                    encoder=encoder,fontfile=font,aspect=aspect,
                    progress_fraction=progress_fraction,
                    source_has_audio=source_has_audio,
                    ass_path=str(ass_candidate),
                    stabilize_report=stabilize_report,
                decode_report=decode_report,
                capture_duplicate_ratio=capture_duplicate_ratio,
                    video_from_capture=video_from_capture,
                    capture_ranges=capture_ranges)
            finally:
                ass_candidate.unlink(missing_ok=True)
        except media.MediaError:
            # ASS render failed: retry once through drawtext rather
            # than losing the whole styled segment to the clean
            # fallback in render_checked.
            return render_segment(
                source,shot,dst,ffmpeg,style,capture=capture,
                capture_audio=capture_audio,
                capture_audio_offset=capture_audio_offset,
                capture_offset=capture_offset,draft=draft,
                encoder=encoder,fontfile=font,aspect=aspect,
                progress_fraction=progress_fraction,
                source_has_audio=source_has_audio,ass_path="",
                stabilize_report=stabilize_report,
                    decode_report=decode_report,
                    capture_duplicate_ratio=capture_duplicate_ratio,
                    video_from_capture=video_from_capture,
                    capture_ranges=capture_ranges)
    n=shot["output_end"]-shot["output_start"];d=sec(n)
    if n<1:raise media.MediaError("invalid segment length")
    # fix64: explicit 3D overlay ranges (multiangle contrast
    # climax); validated once here so every path below and the
    # render_checked record agree.  An explicit empty list is a
    # recording-only shot: the filmed take is not even decoded
    # or stabilized.
    capture_ranges=_validated_capture_ranges(capture_ranges,n)
    stabilized=None
    if capture is not None and not draft \
            and capture_ranges!=[]:
        stab_detail={}
        stabilized,method=_stabilized_capture(
            media.local_file(capture),ffmpeg,dst,encoder=encoder,
            report=stab_detail)
        if stabilize_report is not None:
            stabilize_report.update(
                {"method":method if stabilized else None,
                 "fallback_reason":None if stabilized else method,
                 **stab_detail})
        if stabilized is not None:
            capture=stabilized
    try:
        rendered,gpu_used=_render_segment_paths(
            source,shot,dst,ffmpeg,style,capture=capture,
            capture_audio=capture_audio,
            capture_audio_offset=capture_audio_offset,
            capture_offset=capture_offset,draft=draft,encoder=encoder,
            font=font,normalize=normalize,encode=encode,size=size,
            aspect=aspect,progress_fraction=progress_fraction,
            source_has_audio=source_has_audio,ass_path=ass_path,n=n,d=d,
            capture_duplicate_ratio=capture_duplicate_ratio,
            video_from_capture=video_from_capture,
            capture_ranges=capture_ranges)
        if decode_report is not None:
            decode_report.update({
                "encoder":rendered,
                "encoder_profile":(media.nvenc_profile_name(ffmpeg)
                                   if rendered=="h264_nvenc" else None),
                "gpu_decode":gpu_used})
        return rendered
    finally:
        if stabilized is not None:
            Path(stabilized).unlink(missing_ok=True)


def _render_segment_paths(source,shot,dst,ffmpeg,style,*,capture,
                          capture_audio,capture_audio_offset,
                          capture_offset,draft,encoder,font,normalize,
                          encode,size,aspect,progress_fraction,
                          source_has_audio,ass_path,n,d,
                          capture_duplicate_ratio=None,
                          video_from_capture=False,
                          capture_ranges=None):
    # fix35-A: GPU decode on video inputs only (never the WAV);
    # _call_with_gpu_decode retries CPU decode on failure.
    gpu=_gpu_decode_args(encoder,draft)
    # fix63: with NVENC the encode is on the GPU and decode
    # too, so the CPU budget belongs to the filter graph
    # (grade/glow/warp are the render bottleneck, 1842).
    # 3 workers x 3 filter threads fits the 6C/12T PC; the
    # libx264 path keeps 2 (its encoder already takes 4
    # threads per segment).
    filter_threads="3" if encoder=="h264_nvenc" and not draft else "2"
    if source is None:
        # Filming-only: the filmed take is the video, the filmed WAV is
        # the game audio. Both are required.
        if capture is None or capture_audio is None:
            raise media.MediaError("撮影のみの描画には撮影MP4と撮影WAVの両方が必要です")
        capture=media.local_file(capture)
        capture_audio=media.local_file(capture_audio)
        try:
            offset=float(capture_audio_offset)
        except (TypeError,ValueError) as exc:
            raise media.MediaError("撮影音声のオフセットが不正です") from exc
        if not 0<=offset<=3:
            raise media.MediaError("撮影音声のオフセットが範囲外です（0〜3秒）")
        coff=_capture_offset(capture_offset)
        args=[ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
              "-ss",f"{coff:.9f}",*gpu,
              "-protocol_whitelist","file,pipe","-i",capture,
              "-ss",f"{offset:.9f}","-protocol_whitelist","file,pipe","-i",capture_audio]
        points=_speed_points(style,n)
        dedupe=_dedupe_blend_chain(capture_duplicate_ratio,n,interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate"))
        graph=f"[0:v:0]{normalize},trim=end_frame={n},setpts=PTS-STARTPTS{dedupe}[rawv];"
        graph+=_warp_video("rawv",points,"v",interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate")) if points else "[rawv]null[v];"
        graph+="[v]"+effect_filter(style,shot,fontfile=font,size=size,ass_path=ass_path or None,ffmpeg=ffmpeg)+"[outv];"
        graph+=(f"[1:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
                f"apad,atrim=duration={d},asetpts=PTS-STARTPTS[rawa];")
        graph+=_warp_audio("rawa",points,"outa") if points else "[rawa]anull[outa]" 
        args+=["-filter_complex_threads",filter_threads,"-filter_complex",graph,"-map","[outv]","-map","[outa]",
               "-t",d,"-r","60","-fps_mode","cfr",*encode,dst]
        used=_call_with_gpu_decode(
            args,dst,gpu_decode=bool(gpu),
            progress_fraction=progress_fraction,
            total_seconds=float(d) if progress_fraction is not None else None)
        media.verify_candidate(dst)
        return encoder,used
    if video_from_capture:
        # fix59: multiangle base is the 3D composite take; the
        # recording contributes ONLY its game audio (same sync
        # model the mixed cutaway already used).  No recording
        # picture, no cutaway overlay.
        if capture is None:
            raise media.MediaError(
                "3D映像を土台にする描画には撮影MP4が必要です")
        source=media.local_file(source)
        capture=media.local_file(capture)
        args=[ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
              "-ss",sec(shot["source_start"]),
              "-protocol_whitelist","file,pipe","-i",source,
              "-ss",f"{_capture_offset(capture_offset):.9f}",*gpu,
              "-protocol_whitelist","file,pipe","-i",capture]
        points=_speed_points(style,n)
        dedupe=_dedupe_blend_chain(
            capture_duplicate_ratio,n,
            interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate"))
        graph=(f"[1:v:0]{normalize},trim=end_frame={n},"
               f"setpts=PTS-STARTPTS{dedupe}[rawv];")
        graph+=(_warp_video(
            "rawv",points,"v",
            interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate"))
            if points else "[rawv]null[v];")
        graph+=("[v]"+effect_filter(
            style,shot,fontfile=font,size=size,
            ass_path=ass_path or None,ffmpeg=ffmpeg)+"[outv];")
        if source_has_audio:
            graph+=(f"[0:a:0]aresample=48000:async=1:first_pts=0,"
                    f"aformat=channel_layouts=stereo,"
                    f"apad,atrim=duration={d},"
                    f"asetpts=PTS-STARTPTS[rawa];")
            graph+=(_warp_audio("rawa",points,"outa")
                    if points else "[rawa]anull[outa]")
        else:
            graph+=(f"anullsrc=channel_layout=stereo:"
                    f"sample_rate=48000,atrim=duration={d},"
                    f"asetpts=PTS-STARTPTS[outa]")
        args+=["-filter_complex_threads",filter_threads,
               "-filter_complex",graph,
               "-map","[outv]","-map","[outa]",
               "-t",d,"-r","60","-fps_mode","cfr",*encode,dst]
        used=_call_with_gpu_decode(
            args,dst,gpu_decode=bool(gpu),
            progress_fraction=progress_fraction,
            total_seconds=float(d)
            if progress_fraction is not None else None)
        media.verify_candidate(dst)
        return encoder,used
    source=media.local_file(source)
    args=[ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-ss",sec(shot["source_start"]),
          *gpu,"-protocol_whitelist","file,pipe","-i",source]
    points=_speed_points(style,n)
    # fix64: explicit ranges=[] is a recording-only shot (the
    # contrast structure's no-climax case); do not decode the
    # filmed take at all then.
    use_camera=bool(capture is not None) and capture_ranges!=[]
    # fix50 mixed version: recording is the main footage and
    # the filmed 3D camera accents the cutaway ranges outside
    # the protected kill window (kill moment stays on the
    # actual-match recording).  Replay-only (source None)
    # remains all-3D above.
    # fix64 multiangle contrast: capture_ranges carries the
    # climax ranges instead -- recording opening/transition
    # underneath, 3D overlaid on the kill/finale.  Both inputs
    # are seeked to the same match instant (source_start /
    # capture head offset) and warped identically, and the
    # ranges partition the shot, so match time moves forward
    # across every switch and no instant repeats.
    # fix59 D5: no crop/enlarge on the recording branch
    # (original framing size, zoom 1.0); the filmed 3D branch
    # below keeps its own framing.
    graph=(f"[0:v:0]{normalize}"
           f"{recording_crop_filter(shot,size,aspect)}"
           f",trim=end_frame={n},setpts=PTS-STARTPTS[rawgame];")
    graph+=_warp_video("rawgame",points,"game",interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate")) if points else "[rawgame]null[game];"
    if use_camera:
        capture=media.local_file(capture)
        args+=["-ss",f"{_capture_offset(capture_offset):.9f}",*gpu,
               "-protocol_whitelist","file,pipe","-i",capture]
        dedupe=_dedupe_blend_chain(capture_duplicate_ratio,n,interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate"))
        graph+=f"[1:v:0]{normalize},trim=end_frame={n},setpts=PTS-STARTPTS{dedupe}[rawcam];"
        graph+=_warp_video("rawcam",points,"cam",interpolate=_ffmpeg_has_filter(ffmpeg,"minterpolate")) if points else "[rawcam]null[cam];"
        ranges=(capture_ranges if capture_ranges is not None
                else cutaway_ranges(shot))
        if ranges:
            graph+=_cutaway_graph(ranges,n)
        else:
            graph+="[game]null[v];"
        start="[v]"
    else:start="[game]"
    graph+=start+effect_filter(style,shot,fontfile=font,size=size,ass_path=ass_path or None,ffmpeg=ffmpeg)+"[outv];"
    if source_has_audio:
        graph+=(f"[0:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
                f"apad,atrim=duration={d},asetpts=PTS-STARTPTS[rawa];")
        graph+=_warp_audio("rawa",points,"outa") if points else "[rawa]anull[outa]" 
    else:
        # Clip without game audio (design 4.1): silence for this
        # shot, music only -- never substitute another file's audio.
        graph+=(f"anullsrc=channel_layout=stereo:sample_rate=48000,"
                f"atrim=duration={d},asetpts=PTS-STARTPTS[outa]")
    args+=["-filter_complex_threads",filter_threads,"-filter_complex",graph,"-map","[outv]","-map","[outa]",
           "-t",d,"-r","60","-fps_mode","cfr",*encode,dst]
    used=_call_with_gpu_decode(
        args,dst,gpu_decode=bool(gpu),
        progress_fraction=progress_fraction,
        total_seconds=float(d) if progress_fraction is not None else None)
    media.verify_candidate(dst)
    return encoder,used


def verify_segment(path,frames,ffmpeg,ffprobe,aspect=ASPECT_HORIZONTAL):
    """Segment readback for a full segment. `aspect` is the expected
    shape: "16:9" expects 1920x1080, "9:16" expects 1080x1920. An
    unknown aspect fails loudly."""
    if type(frames) is not int or frames<=0:
        raise media.MediaError("検証する区間のフレーム数が不正です")
    media.verify_candidate(path)
    info=media.probe(path,ffprobe,count=True)
    v,a=media.stream(info,"video"),media.stream(info,"audio")
    try:
        real=int(v["nb_read_frames"])
        fps=float(Fraction(v["avg_frame_rate"]))
        vd,ad=media.duration(info,"video"),media.duration(info,"audio")
    except (KeyError,ValueError,ZeroDivisionError) as exc:
        raise media.MediaError("segment timing readback unavailable") from exc
    ew,eh=_expected_size(False,aspect)
    if not (real==frames and abs(fps-FPS)<.03 and abs(vd-frames/FPS)<=.025 and
            abs(ad-frames/FPS)<=.035 and v.get("codec_name")=="h264" and
            v.get("pix_fmt")=="yuv420p" and v.get("width")==ew and v.get("height")==eh and
            a.get("codec_name")=="pcm_s16le" and a.get("sample_rate")=="48000" and a.get("channels")==2):
        raise media.MediaError("segment frame/codec/audio duration HOLD")
    q=media.call([ffmpeg,"-hide_banner","-v","info","-nostdin","-xerror","-protocol_whitelist","file,pipe",
                  "-i",path,"-map","0:v:0","-an","-vf",
                  "fps=10,scale=160:90:flags=fast_bilinear,blackdetect=d=0.3:pix_th=0.10:pic_th=0.98,freezedetect=n=-55dB:d=0.7",
                  "-f","null","-"],timeout=1200)
    log=q.stderr.decode("utf-8","replace")
    intervals=_black_intervals(log)
    # fix45: black touching a segment edge is the designed mist
    # dip / finale fade (the 1403 replay-only version died on
    # this HOLD although normal/multi-angle passed).  Only a
    # sustained black interval in the MIDDLE of the segment --
    # a buried/black take hiding the kill -- still HOLDs, and
    # the message names the interval so the log is diagnosable.
    middle=[(s,e) for s,e in intervals
            if not (s<=0.15 and e<=0.45)
            and not (e>=vd-0.15 and s>=vd-1.35)]
    if middle:
        s,e=middle[0]
        raise media.MediaError(
            f"segment sustained black frame HOLD ({s:.2f}-{e:.2f}s)")
    return {"frames":real,"fps":fps,"video_seconds":vd,"audio_seconds":ad,
            "black_detected":bool(intervals),
            "black_edge_intervals":[[round(s,3),round(e,3)]
                                    for s,e in intervals],
            "freeze_candidate":"freeze_start" in log,
            "qa_proxy":"160x90@10fps",
            "visual_subject_qa":"NOT_RUN"}


def _black_intervals(log):
    """[(start,end)] seconds from blackdetect log lines."""
    out=[]
    for m in re.finditer(
            r"black_start:\s*(\d+\.?\d*)\s+black_end:\s*(\d+\.?\d*)",
            log):
        out.append((float(m.group(1)),float(m.group(2))))
    return out


def verify_segment_light(path,frames,ffprobe,aspect=ASPECT_HORIZONTAL):
    """Light readback for a draft segment: frame count / fps / duration
    / codec only. No black-frame or freeze detection (a draft is a
    timing check, and the slow second FFmpeg pass would defeat the
    point of a fast draft). Expects 960x540 for "16:9" and 540x960
    for "9:16"."""
    if type(frames) is not int or frames<=0:
        raise media.MediaError("検証する区間のフレーム数が不正です")
    media.verify_candidate(path)
    info=media.probe(path,ffprobe,count=True)
    v,a=media.stream(info,"video"),media.stream(info,"audio")
    try:
        real=int(v["nb_read_frames"])
        fps=float(Fraction(v["avg_frame_rate"]))
        vd,ad=media.duration(info,"video"),media.duration(info,"audio")
    except (KeyError,ValueError,ZeroDivisionError) as exc:
        raise media.MediaError("draft segment timing readback unavailable") from exc
    ew,eh=_expected_size(True,aspect)
    if not (real==frames and abs(fps-FPS)<.03 and abs(vd-frames/FPS)<=.025 and
            abs(ad-frames/FPS)<=.035 and v.get("codec_name")=="h264" and
            v.get("pix_fmt")=="yuv420p" and v.get("width")==ew and v.get("height")==eh and
            a.get("codec_name")=="pcm_s16le" and a.get("sample_rate")=="48000" and a.get("channels")==2):
        raise media.MediaError("draft segment frame/codec/audio duration HOLD")
    return {"frames":real,"fps":fps,"video_seconds":vd,"audio_seconds":ad,
            "black_detected":False,"freeze_candidate":False,
            "visual_subject_qa":"NOT_RUN"}


def render_checked(source,shot,root,filename,ffmpeg,ffprobe,style,*,capture=None,capture_audio=None,capture_audio_offset=0.,capture_offset=0.,draft=False,encoder_policy="auto",aspect=ASPECT_HORIZONTAL,progress_fraction=None,source_has_audio=True,capture_duplicate_ratio=None,video_from_capture=False,capture_ranges=None):
    """One bounded conservative FX retry; never hide capture or final QA failure.

    Filming-only (source is None, replay-only mode): `capture` (filmed
    MP4) and `capture_audio` (filmed native WAV) are required, plus the
    audio offset from the capture QA; all three are passed through to
    render_segment. The fallback (clean style) retry is unchanged.

    Draft preview (draft=True): renders at 960x540 / ultrafast / CRF 28
    and checks the segment with the light readback only (no black-frame
    or freeze pass). draft=False is the previous behaviour.

    Encoder (draft=False only): `encoder_policy` is resolved once per
    segment via resolve_encoder. When NVENC is selected and the segment
    render fails, the same segment is retried once with libx264
    (Trial's performance_diagnostics retry idea); the result records
    "encoder" (the encoder actually used) and "encoder_fallback"
    (True only when the libx264 retry saved the segment). A second
    failure raises MediaError (no infinite retry). Draft is always
    libx264: the policy is ignored and no probe runs (a draft must
    not depend on a GPU).  fix35-A: the result also records
    "encoder_profile" (adopted NVENC ladder profile, else None)
    and "gpu_decode" (True only when -hwaccel cuda actually
    produced the segment; a CPU-decode retry records False), so
    QA/logs show exactly how each segment was rendered.  The
    existing "encoder"/"encoder_fallback" keys are unchanged.

    Aspect: "16:9" (default) or "9:16". The aspect is recorded in the
    result ("aspect") and the vertical size is checked by the verify
    calls. Cinema bars are skipped for vertical (design section 4.5)
    and recorded as "bars_disabled_vertical" (True only when the
    rendered style actually asked for bars); the production is not
    stopped for it.
    """
    style=validate_style(style)
    if not isinstance(shot,dict) or type(shot.get("output_start")) is not int \
            or type(shot.get("output_end")) is not int:
        raise media.MediaError("ショットの区間が不正です")
    if not isinstance(filename,str) or not filename.strip() \
            or "/" in filename or "\\" in filename or filename in (".",".."):
        raise media.MediaError("区間ファイル名が不正です")
    root=Path(root)
    if not root.is_dir():
        raise media.MediaError("描画先フォルダがありません")
    n=shot["output_end"]-shot["output_start"]
    if n<1:
        raise media.MediaError("ショットの区間が不正です")
    dest=root/filename
    if dest.exists():raise media.MediaError("segment destination already exists")
    fallback={"style":"clean","grade":0.,"accent":0.}
    if draft:
        encoder="libx264"
    else:
        encoder,_probe_reason=resolve_encoder(encoder_policy,ffmpeg)
    for index,actual in enumerate((style,fallback)):
        candidate=root/(filename+f".try{index}.mov")
        attempts=[encoder] if encoder=="libx264" else [encoder,"libx264"]
        rendered=None
        last_exc=None
        for enc in attempts:
            # fix26-8: delete any stale try-candidate before drawing
            # (render_segment also does), so -n can never adopt it.
            media.prepare_candidate(candidate)
            try:
                segment_kwargs={}
                if progress_fraction is not None:
                    segment_kwargs["progress_fraction"]=progress_fraction
                stabilize_report={}
                decode_report={}
                rendered=render_segment(source,shot,candidate,ffmpeg,actual,capture=capture,
                                        stabilize_report=stabilize_report,
                                        decode_report=decode_report,
                                        capture_audio=capture_audio,capture_audio_offset=capture_audio_offset,
                                        capture_offset=capture_offset,
                                        draft=draft,encoder=enc,aspect=aspect,
                                        source_has_audio=source_has_audio,
                                        capture_duplicate_ratio=capture_duplicate_ratio,
                                        video_from_capture=video_from_capture,
                                        capture_ranges=capture_ranges,
                                        **segment_kwargs)
                break
            except media.MediaError as exc:
                last_exc=exc
                if candidate.exists():candidate.unlink()
                if enc=="libx264":
                    break
                # NVENC failed: retry once with libx264, same style.
        if rendered is None:
            if index or style==fallback:raise last_exc
            continue
        try:
            qa=(verify_segment_light(candidate,n,ffprobe,aspect) if draft
                else verify_segment(candidate,n,ffmpeg,ffprobe,aspect))
        except media.MediaError:
            if candidate.exists():candidate.unlink()
            if index or style==fallback:raise
            continue
        # Candidate is private to this new work directory. Verify
        # existence/size/duration once more before it becomes the
        # segment (verify_segment above already checked frames).
        media.verify_candidate(candidate,expected_seconds=n/FPS,
                               ffprobe=ffprobe,tolerance=0.15)
        if dest.exists() or dest.is_symlink():
            raise media.MediaError("segment destination already exists")
        candidate.rename(dest)
        media.verify_candidate(dest)
        # The fallback flag describes the successful render only: True
        # when NVENC was selected but this segment was saved by the
        # libx264 retry. A failed NVENC attempt on an earlier style
        # does not mark a later NVENC success as a fallback.
        # Kill callout: True when the rendered style wanted a callout
        # but no JP font was found, so the text was skipped (the
        # production is not stopped for a missing font, design 3.5).
        # Cinema bars: True when the rendered style asked for bars
        # but the segment is vertical, so the bars were skipped
        # (design 4.5). Same threshold as _effect_filters (> 0.001).
        return {"style_requested":style,"style_rendered":actual,"automatic_repair":index==1,"qa":qa,
                "encoder":rendered,"encoder_fallback":encoder=="h264_nvenc" and rendered=="libx264",
                "encoder_profile":decode_report.get("encoder_profile"),
                "gpu_decode":bool(decode_report.get("gpu_decode")),
                "aspect":aspect,
                "bars_disabled_vertical":aspect==ASPECT_VERTICAL and (actual.get("effects") or {}).get("bars",0)>0.001,
                "callout_skipped_no_font":bool(actual.get("callout")) and find_jp_font() is None,
                "stabilization":stabilize_report or None,
                "duplicate_repair":bool(_dedupe_blend_chain(capture_duplicate_ratio,n)),
                "capture_duplicate_ratio":capture_duplicate_ratio,
                "video_from_capture":bool(video_from_capture),
                # fix64: explicit 3D overlay ranges actually
                # requested (None = accent cutaway derivation).
                "capture_ranges":(
                    [[a,b] for a,b in _validated_capture_ranges(
                        capture_ranges,n)]
                    if capture_ranges is not None else None)}
    raise media.MediaError("segment HOLD")


def _music_presentation(plan):
    """(volume_expression, sfx_events) for assemble(), or (None, []).

    Reads the auto judgment's per-shot presentation: the music
    envelope follows the energy curve (quiet sections sit lower,
    the climax at full level -- music structure), and each kill
    ducks or briefly stops the music.  Manual plans (no judgment)
    return (None, []) and assemble keeps the old constant mix."""
    judgment = plan.get("auto_judgment") or {}
    rows = judgment.get("shots") or []
    if len(rows) != len(plan.get("shots") or []):
        return None, []
    envelope = []
    sfx = []
    duck_factors = []
    for shot, row in zip(plan["shots"], rows):
        pres = row.get("presentation") or {}
        if not pres:
            return None, []
        energy = pres.get("energy", 0.5)
        # fix56: wider energy envelope (0153 LRA measured
        # 2.2LU, target >=6LU).  Quiet sections sit ~7dB under
        # the climax instead of ~4.5dB; the landing dips below
        # add the short-term contrast.  loudnorm still targets
        # -14LUFS / -1dBTP on the final mix.
        level = 0.32 * (0.58 + 0.68 * energy)
        end = shot["output_end"] / FPS
        envelope.append((end, level))
        for event in pres.get("audio_events") or []:
            t = event["time"]; depth = event["depth"]
            if depth > 0.01:
                # Smooth dip centred just before the kill: the
                # music stops, the kill lands, the music returns.
                width = 0.10 if event["stop"] else 0.16
                duck_factors.append(
                    f"(1-{depth:.3f}*exp(-pow((t-{t - 0.03:.4f})"
                    f"/{width:.3f},2)))")
                # fix56 landing 音抜き (perfect-10: -6..-10dB
                # from kill-150ms, full level back at the kill;
                # the lowpass twin is _music_lowpass_dip_filter).
                # A sine window over [kill-0.15, kill] peaks at
                # kill-75ms; combined with the duck above the
                # deepest point is roughly -8dB and the factor
                # is exactly 1 at the kill frame.  This replaces
                # any kill SFX, which stays banned.
                duck_factors.append(
                    f"if(between(t,{t - 0.15:.4f},{t:.4f}),"
                    f"1-0.55*sin(PI*(t-{t - 0.15:.4f})/0.15),1)")
            # Kill SFX removed (Aimin 2026-12-12): ducking stays,
            # synthesized impact sounds are never mixed.
    if not envelope:
        return None, []
    expr = f"{envelope[-1][1]:.4f}"
    for end, level in reversed(envelope[:-1]):
        expr = f"if(lt(t,{end:.4f}),{level:.4f},{expr})"
    if duck_factors:
        expr = f"({expr})*" + "*".join(duck_factors[:64])
    return expr, sfx[:24]


def _music_lowpass_dip_filter(plan):
    """Lowpass twin of the landing 音抜き, or "".

    fix56 (perfect-10): from kill-150ms the music is lowpassed
    at 800Hz and restored at the kill, together with the
    -6..-10dB volume dip in _music_presentation.  No kill SFX
    is ever added.  Auto plans only (audio_events with a judged
    duck depth); manual plans keep the constant mix.  The
    enable windows are the same [kill-0.15, kill] span as the
    volume dip, so the muffle is already under the dip when it
    switches and lifts exactly on the impact."""
    judgment = plan.get("auto_judgment") or {}
    rows = judgment.get("shots") or []
    if len(rows) != len(plan.get("shots") or []):
        return ""
    windows = []
    for row in rows:
        pres = row.get("presentation") or {}
        for event in pres.get("audio_events") or []:
            if event.get("depth", 0) > 0.01:
                t = float(event["time"])
                windows.append(
                    f"between(t,{max(0., t - 0.15):.4f},{t:.4f})")
    if not windows:
        return ""
    return (",lowpass=f=800:enable='"
            + "+".join(windows[:32]) + "'")


# Finale fade-out length shared by picture and sound (fix36-B,
# Aimin: "最後フェードアウトするなら音楽も合わせて").
# fix56: the fade starts no earlier than FINALE_AFTERGLOW_FRAMES
# after the last kill and shortens to fit the remaining tail,
# so the final kill is never crushed by the fade (0153).  The
# audio side mirrors the same window; a plan without a finale
# tail (manual / truncated) still ends on the same 1.2s ease
# instead of cutting the music mid-phrase.
FINALE_FADE_FRAMES=72
FINALE_AFTERGLOW_FRAMES=24  # 0.40s of afterglow before fading


def _finale_fade_window(shot, n_frames):
    """(fade_start_frame, fade_frames) within a finale shot.

    Segment-local frames.  The fade would normally occupy the
    last FINALE_FADE_FRAMES; if that would start before the
    afterglow point (last kill + 0.4s), it starts there instead
    and is correspondingly shorter.  A degenerate tail shorter
    than the afterglow keeps a minimal 12-frame fade at the
    very end (the planner owns giving the finale a real tail;
    render never invents frames)."""
    n = int(n_frames)
    if n <= 60:
        return n, 0
    last_kill = None
    start = shot.get("output_start", 0) if isinstance(shot, dict) else 0
    for event in (shot.get("events") or ()) if isinstance(shot, dict) else ():
        if isinstance(event, dict) \
                and type(event.get("output_frame")) is int:
            at = event["output_frame"] - start
            if last_kill is None or at > last_kill:
                last_kill = at
    if last_kill is None and isinstance(shot, dict) \
            and type(shot.get("anchor_output")) is int:
        last_kill = shot["anchor_output"] - start
    fade_start = n - min(FINALE_FADE_FRAMES, n // 2)
    if last_kill is not None:
        fade_start = max(fade_start,
                         last_kill + FINALE_AFTERGLOW_FRAMES)
    fade_start = min(fade_start, n - 12)
    return fade_start, n - fade_start


def _finale_audio_fade_seconds(plan):
    """Audio fade-out seconds for assemble(), matched to the
    finale picture fade.  0.0 only for a degenerate plan too
    short to fade (the mix then stays as it was)."""
    try:
        total=plan["duration_frames"]/FPS
        last=plan["shots"][-1]
        n=last["output_end"]-last["output_start"]
    except (KeyError,IndexError,TypeError):
        return 0.0
    if last.get("finale_tail") and n>60:
        # fix56: mirror the picture afterglow window exactly.
        fade=_finale_fade_window(last,n)[1]/FPS
    else:
        fade=FINALE_FADE_FRAMES/FPS
    fade=min(fade,total/2)
    return round(fade,3) if fade>=0.05 else 0.0


# fix38: -14 LUFS target (19:00 measured -17.7 LUFS).
# loudnorm single-pass on the final mix, true-peak ceiling
# -1dB, then back to 48kHz for the AAC encode; the limiter
# and finale fade stay after it.
AUDIO_TARGET_LUFS=-14.0
def _loudness_filter():
    return (f"loudnorm=I={AUDIO_TARGET_LUFS:.0f}:TP=-1.0:LRA=11,"
            "aresample=48000,")


def _audio_fade_filter(plan):
    """Filter fragment (leading comma) fading the final mix --
    music AND game audio together, after the limiter so the
    fade truly reaches silence -- out over the finale picture
    fade.  curve=hsin (half sine) eases both ends, matching
    the smoothstep finale pull-back; "" when no fade applies.
    Total duration and every kill/beat position are unchanged:
    afade only scales samples inside the last seconds."""
    fade=_finale_audio_fade_seconds(plan)
    if not fade:
        return ""
    total=plan["duration_frames"]/FPS
    return (f",afade=t=out:st={total-fade:.3f}:d={fade:.3f}"
            f":curve=hsin")




def _assemble_concat(root,segments,music,plan,start,ffmpeg,ffprobe,progress,draft=False,aspect=ASPECT_HORIZONTAL,progress_fraction=None):
    """Join rendered segments and mix the continuous music track.

    Draft preview (draft=True): identical join and mix, but the final
    objective QA (verify_output, 1080p/h264/aac checks) is skipped --
    a 540p draft cannot pass it. Returns a light qa dict with
    status "DRAFT" instead. draft=False is the previous behaviour.

    Aspect: "16:9" (default) or "9:16". The segments are joined with
    -c:v copy (resolution-independent); only the final QA
    (verify_output) takes the aspect, so a vertical output is checked
    against 1080x1920 instead of 1920x1080.
    """
    if not isinstance(plan,dict) or type(plan.get("duration_frames")) is not int \
            or plan["duration_frames"]<=0 or not isinstance(plan.get("shots"),list) \
            or not plan["shots"]:
        raise media.MediaError("結合する計画が不正です")
    media._finite_number(start,"楽曲の開始位置")
    if start<0:
        raise media.MediaError("楽曲の開始位置が不正です")
    if isinstance(segments,(str,bytes)) or not segments:
        raise media.MediaError("結合する区間がありません")
    root=Path(root)
    if not root.is_dir():
        raise media.MediaError("結合先フォルダがありません")
    n=plan["duration_frames"];d=sec(n)
    # Fixed safe filenames only, 0-based sequential segment ordering.
    if len(segments)!=len(plan["shots"]):raise media.MediaError("segment count mismatch")
    for i,name in enumerate(segments):
        if name!=f"segment-{i:04d}.mov":
            raise media.MediaError("invalid segment name")
    # fix26-8: stale concat list / candidate from an earlier attempt
    # in a reused work directory must not block or be adopted.
    lst=media.prepare_candidate(root/"segments.ffconcat")
    with lst.open("x",encoding="ascii") as f:
        f.write("ffconcat version 1.0\n")
        for name,shot in zip(segments,plan["shots"]):
            f.write(f"file '{name}'\nduration {sec(shot['output_end']-shot['output_start'])}\n")
    candidate=media.prepare_candidate(root/"candidate.mp4")
    music_expr,_=_music_presentation(plan)
    # fix36-B: music + game audio fade out with the finale
    # picture fade (both mix branches, concat path).
    audio_fade=_audio_fade_filter(plan)
    if music_expr is None:
        ag=("[0:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"volume='{media.game_audio_volume_expr(plan['shots'])}':eval=frame[g];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={d},asetpts=PTS-STARTPTS,volume=0.32[m];"
            "[g][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"{_loudness_filter()}alimiter=limit=0.94:latency=1{audio_fade}[a]")
    else:
        parts=["[0:a]aresample=48000,aformat=channel_layouts=stereo,"
               f"volume='{media.game_audio_volume_expr(plan['shots'])}':eval=frame[g]",
               f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={d},"
               f"asetpts=PTS-STARTPTS,volume='{music_expr}':eval=frame"
               f"{_music_lowpass_dip_filter(plan)}[m]"]
        labels=["[g]","[m]"]
        parts.append("".join(labels)
                     +f"amix=inputs={len(labels)}:duration=first"
                     ":dropout_transition=0:normalize=0,"
                     f"{_loudness_filter()}alimiter=limit=0.94:latency=1{audio_fade}[a]")
        ag=";".join(parts)
    progress("連続BGMと実プレイ音を合成中")
    media.call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-f","concat","-safe","1",
                "-protocol_whitelist","file,pipe","-i",lst,"-ss",f"{start:.9f}",
                "-protocol_whitelist","file,pipe","-i",music,"-filter_complex",ag,
                "-map","0:v:0","-map","[a]","-t",d,"-c:v","copy","-c:a","aac","-b:a","320k",
                "-ar","48000","-ac","2","-movflags","+faststart",candidate],timeout=1200,
                progress_fraction=progress_fraction,
                total_seconds=float(d) if progress_fraction is not None else None)
    media.verify_candidate(candidate,expected_seconds=float(d),
                           ffprobe=ffprobe,tolerance=0.15)
    progress("下書きの軽い確認中" if draft else "最終MP4の客観品質検査中")
    if draft:
        info=media.probe(candidate,ffprobe)
        v=media.stream(info,"video")
        vd=media.duration(info,"video")
        qa={"status":"DRAFT",
            "frames":round(vd*FPS),
            "fps":60.0,
            "video_seconds":vd,
            "audio_seconds":media.duration(info,"audio"),
            "width":v.get("width"),"height":v.get("height"),
            "music_and_game_mix":"original_recording_audio_plus_continuous_music",
            "gpu_filter_execution":"NOT_USED",
            "video_encoder":"libx264",
            # fix35-A: concat joins with -c:v copy -- no video
            # decode/encode happens here at all, so GPU decode /
            # NVENC would only add a lossy re-encode.  The segment
            # rows carry the encoder/profile actually used.
            "assemble_encoder":"copy",
            "assemble_encoder_profile":None,
            "assemble_gpu_decode":False,
            "audio_fade_out_seconds":_finale_audio_fade_seconds(plan)}
        return candidate,qa
    qa=media.verify_output(candidate,n,ffmpeg,ffprobe,aspect)
    qa["music_and_game_mix"]="original_recording_audio_plus_continuous_music"
    qa["gpu_filter_execution"]="NOT_USED"
    qa["video_encoder"]="libx264"
    qa["assemble_encoder"]="copy"
    qa["assemble_encoder_profile"]=None
    qa["assemble_gpu_decode"]=False
    qa["audio_fade_out_seconds"]=_finale_audio_fade_seconds(plan)
    return candidate,qa

# Scene-transition width bounds (fix36-B, Aimin: scenes should
# connect smoothly).  The floor lifts even an old plan's short
# 0.18-0.30s dissolve to a connected 0.40s; the cap keeps the
# blend inside the incoming pre-roll approach.  The per-plan
# defaults live in presentation.build_presentation.
TRANSITION_MIN_SECONDS=0.12
TRANSITION_MAX_SECONDS=0.30
# Slow drift zoom applied to the freeze-padded outgoing tail
# during a scene xfade (fix36-B): the cloned last frame keeps
# easing in by this fraction (smoothstep) instead of sitting
# frozen under the dissolve, so the outgoing scene feels like
# the camera is still moving as it hands over.  Only the padded
# tail frames are resampled; the real footage is untouched.
TRANSITION_TAIL_DRIFT=0.025


def _plan_transitions(plan):
    """Per-boundary xfade choices from auto presentation, or None.

    Returns a list aligned with shots[:-1] of (name, duration).
    Duration is floored/capped to
    [TRANSITION_MIN_SECONDS, TRANSITION_MAX_SECONDS] (fix36-B)
    and capped so the blend ends at least 0.1s before the next
    shot's kill anchor: the transition lives in pre-roll and
    never covers the kill moment.  Total duration and kill/beat
    positions do not move (the outgoing tail is padded by
    exactly the transition width).  Manual plans return None
    and keep the concat-copy join."""
    judgment = plan.get("auto_judgment") or {}
    rows = judgment.get("shots") or []
    shots = plan.get("shots") or []
    if len(rows) != len(shots) or len(shots) < 2:
        return None
    transitions = []
    for row, next_shot in zip(rows, shots[1:]):
        pres = row.get("presentation") or {}
        transition = pres.get("transition") or {}
        name = transition.get("name")
        duration = transition.get("duration")
        if not name or not isinstance(duration, (int, float)) \
                or isinstance(duration, bool):
            return None
        # fix61: ffmpeg xfade "fade" fades THROUGH BLACK
        # (1620 black frames at every fade boundary).
        # Only true crossfades survive; everything else
        # renders as dissolve, never through black/white.
        if name not in ("dissolve",):
            name = "dissolve"
        duration = min(max(float(duration), TRANSITION_MIN_SECONDS),
                       TRANSITION_MAX_SECONDS)
        anchor = next_shot.get("anchor_output")
        if isinstance(anchor, int):
            pre_roll = (anchor - next_shot["output_start"]) / FPS
            duration = min(duration, pre_roll - 0.10)
        if duration < 0.05:
            transitions.append((None, 0.0))
        else:
            transitions.append((name, round(duration, 3)))
    return transitions



def _raise_maxrate(args, maxrate, bufsize):
    """Copy of encode args with -maxrate/-bufsize raised (or added)."""
    out=[]; skip=False
    for i,arg in enumerate(args):
        if skip:
            skip=False; continue
        if arg in ("-maxrate","-bufsize"):
            skip=True; continue
        out.append(arg)
    return out+["-maxrate",maxrate,"-bufsize",bufsize]


def _drift_tail_parts(label,duration,tag,out=None):
    """Filter parts drifting a freeze tail in slowly.

    `label` is a stream of exactly the transition-length
    tail frames; the output label is `out` (default
    f"{tag}tail").  Size-
    agnostic (finale pull-back pattern): scale the tail up
    relative to iw/ih and overlay it centred on a same-size
    black canvas, so the output size never changes whatever
    the segment size is.  Shared by the xfade assemble and
    the smart-cut head pieces so both dissolves look the
    same."""
    prog=f"clip(t/{duration:.3f},0,1)"
    smooth=f"({prog}*{prog}*(3-2*{prog}))"
    return [
        f"[{label}]split[{tag}bg][{tag}fg]",
        f"[{tag}bg]drawbox=x=0:y=0:w=iw:h=ih:"
        f"color=black:t=fill[{tag}black]",
        f"[{tag}fg]scale=w='trunc(iw*(1+"
        f"{TRANSITION_TAIL_DRIFT}*{smooth})/2)*2'"
        f":h='trunc(ih*(1+{TRANSITION_TAIL_DRIFT}"
        f"*{smooth})/2)*2':eval=frame:flags=lanczos,setsar=1,"
        f"format=yuv420p[{tag}big]",
        f"[{tag}black][{tag}big]overlay=x='(W-w)/2'"
        f":y='(H-h)/2':eval=frame,setsar=1,"
        f"format=yuv420p[{out or tag+'tail'}]"]


def _game_music_mix_parts(current_a,music_index,plan,d):
    """Filter parts mixing game audio + continuous music.

    `current_a` is the joined game-audio label, the music is
    input `music_index`; output label [a].  Shared by the
    xfade and smart-cut assembles (the concat assemble has
    its own single-input variant)."""
    music_expr,_=_music_presentation(plan)
    parts=[f"[{current_a}]volume="
           f"'{media.game_audio_volume_expr(plan['shots'])}'"
           ":eval=frame[g]"]
    if music_expr is None:
        parts.append(f"[{music_index}:a]aresample=48000,"
                     f"aformat=channel_layouts=stereo,"
                     f"atrim=duration={d},asetpts=PTS-STARTPTS,"
                     f"volume=0.32[m]")
    else:
        parts.append(f"[{music_index}:a]aresample=48000,"
                     f"aformat=channel_layouts=stereo,"
                     f"atrim=duration={d},asetpts=PTS-STARTPTS,"
                     f"volume='{music_expr}':eval=frame"
                     f"{_music_lowpass_dip_filter(plan)}[m]")
    parts.append("[g][m]amix=inputs=2:duration=first"
                 ":dropout_transition=0:normalize=0,"
                 f"{_loudness_filter()}alimiter=limit=0.94:latency=1"
                 f"{_audio_fade_filter(plan)}[a]")
    return parts


# fix63 smart-cut assemble: the xfade assemble re-encodes
# the WHOLE video a second time (segments were already
# encoded once), although only the dissolve windows
# (0.12-0.30s per boundary) actually change pixels.  Here
# only each incoming segment's head -- from its first frame
# to the first keyframe after the dissolve (segments are
# GOP-60, bf=0, so frame 60) -- is re-encoded with the
# dissolve baked in, with the exact encoder settings the
# segments themselves used; everything else is stream-
# copied and the pieces are concat-copied with the audio
# mix.  Copied frames are bit-identical to the segment
# encode, so quality cannot drop; the head re-encode is at
# segment quality (CRF16 / adopted NVENC profile), the same
# generation the xfade path produced everywhere.
#
# Eligibility is strict, because stream-copy concatenation
# is only valid when every piece shares codec parameters:
# the caller must state the uniform segment encoder (mixed
# NVENC/libx264 fallback bundles are excluded upstream),
# every segment must probe as the same h264 shape/profile/
# level at 60fps, every segment's video track timescale
# must be exactly 60000 (the ENCODE/NVENC tail value the
# re-encoded heads carry -- a segment from an NVENC fallback
# tail without -video_track_timescale, or a reused older
# segment, concat-copies into broken timestamps against the
# 60000 heads), and a keyframe must sit exactly at the copy
# start frame.  Any doubt or failure raises MediaError and
# assemble() falls back to the full xfade re-encode,
# recording the reason in qa["smartcut_skipped"] --
# smart-cut can only ever make a production faster, never
# broken.  MONTAGE_SMARTCUT=0 disables it.
SMARTCUT_HEAD_FRAMES=60
SMARTCUT_VIDEO_TRACK_TIMESCALE=60000


def _smartcut_keyframe_at(path,ffprobe,frame):
    """True when packet `frame` of the video is a keyframe.

    Segments are bf=0, so packet order is presentation
    order.  Any probe failure is False (ineligible)."""
    try:
        q=media.call([ffprobe,"-v","error",
                      "-protocol_whitelist","file,pipe",
                      "-select_streams","v:0",
                      "-show_entries","packet=flags",
                      "-of","csv=p=0",str(path)],timeout=120)
    except Exception:
        return False
    flags=q.stdout.decode("utf-8","replace").splitlines()
    return frame<len(flags) and "K" in flags[frame]


def _assemble_smartcut(root,segments,music,plan,start,ffmpeg,ffprobe,
                       progress,transitions,aspect,
                       segment_encoder,progress_fraction=None):
    root=Path(root)
    if os.environ.get("MONTAGE_SMARTCUT")=="0":
        raise media.MediaError("smartcut disabled by env")
    if segment_encoder not in ("libx264","h264_nvenc"):
        raise media.MediaError(
            f"smartcut: segment encoder unknown ({segment_encoder})")
    shots=plan["shots"]
    lengths=[s["output_end"]-s["output_start"] for s in shots]
    n=plan["duration_frames"]; d=sec(n)
    # Uniform codec parameters across segments.
    shape=None
    for name in segments:
        info=media.probe(root/name,ffprobe)
        v=media.stream(info,"video")
        try:
            fps=float(Fraction(v["avg_frame_rate"]))
        except (KeyError,ValueError,ZeroDivisionError):
            raise media.MediaError("smartcut: segment fps unknown")
        current=(v.get("codec_name"),v.get("width"),
                 v.get("height"),v.get("pix_fmt"),
                 v.get("profile"),v.get("level"))
        if current[0]!="h264" or abs(fps-FPS)>.03:
            raise media.MediaError(
                f"smartcut: segment not h264/60fps ({current})")
        # Track timescale (ffprobe stream time_base, e.g.
        # "1/60000"): the copied pieces keep the segment's,
        # the re-encoded heads carry 60000, and concat-copy
        # across differing timescales corrupts timestamps.
        # Judge ineligible up front (xfade fallback) instead
        # of discovering it in a broken candidate.
        try:
            timescale=Fraction(v["time_base"])
            timescale=(timescale.denominator
                       if timescale.numerator==1 else None)
        except (KeyError,ValueError,ZeroDivisionError):
            timescale=None
        if timescale!=SMARTCUT_VIDEO_TRACK_TIMESCALE:
            raise media.MediaError(
                "smartcut: segment video_track_timescale "
                f"{timescale} != "
                f"{SMARTCUT_VIDEO_TRACK_TIMESCALE} ({name}); "
                "concat-copy would corrupt timestamps")
        if shape is None:
            shape=current
        elif current!=shape:
            raise media.MediaError(
                "smartcut: segment codec parameters differ "
                f"({shape} vs {current})")
    if segment_encoder=="h264_nvenc":
        encode=media.nvenc_encode_args(ffmpeg)
        if not encode:
            raise media.MediaError(
                "smartcut: no adopted NVENC profile")
        profile_name=media.cached_nvenc_profile_name(ffmpeg)
    else:
        encode=ENCODE[:ENCODE.index("-c:a")]
        profile_name=None
    # Piece plan: (kind, segment_index, frames, transition)
    pieces=[]
    reencoded=0; copied=0
    for i,(name,length) in enumerate(zip(segments,lengths)):
        transition=transitions[i-1] if i else (None,0.0)
        tname,tduration=transition
        if i==0 or tname is None:
            pieces.append(("copy",i,0,length,None))
            copied+=length
            continue
        head=min(SMARTCUT_HEAD_FRAMES,length)
        dframes=round(tduration*FPS)
        if not 1<=dframes<head:
            raise media.MediaError(
                "smartcut: dissolve does not fit segment head")
        if length>head and not _smartcut_keyframe_at(
                root/name,ffprobe,head):
            raise media.MediaError(
                f"smartcut: no keyframe at frame {head} "
                f"of {name}")
        pieces.append(("head",i,0,head,(tname,tduration)))
        reencoded+=head
        if length>head:
            pieces.append(("copy",i,head,length-head,None))
            copied+=length-head
    if not reencoded or copied<=reencoded:
        raise media.MediaError(
            "smartcut: no copy saving "
            f"(copied {copied} / reencoded {reencoded} frames)")
    piece_dir=root/"smartcut-pieces"
    piece_dir.mkdir(exist_ok=True)
    piece_paths=[piece_dir/f"piece-{j:04d}.mov"
                 for j in range(len(pieces))]
    _t0=time.monotonic()
    try:
        def make_piece(item):
            j,(kind,i,offset,frames,transition)=item
            dst=media.prepare_candidate(piece_paths[j])
            src=root/segments[i]
            if kind=="copy":
                args=[ffmpeg,"-hide_banner","-v","error",
                      "-nostdin","-n"]
                if offset:
                    args+=["-ss",f"{offset/FPS:.9f}"]
                args+=["-protocol_whitelist","file,pipe",
                       "-i",src,"-map","0:v:0",
                       "-frames:v",str(frames),
                       "-c:v","copy","-an",dst]
                media.call(args,timeout=600)
                return
            tname,tduration=transition
            prev=root/segments[i-1]
            prev_len=lengths[i-1]
            dframes=round(tduration*FPS)
            graph=[
                f"[0:v]trim=start_frame={prev_len-1}"
                f":end_frame={prev_len},setpts=PTS-STARTPTS,"
                f"tpad=stop_mode=clone:stop_duration="
                f"{tduration:.3f},trim=end_frame={dframes},"
                f"setpts=PTS-STARTPTS,fps={FPS},"
                f"format=yuv420p[tailraw]"]
            graph+=_drift_tail_parts("tailraw",tduration,"sc",
                                     out="tail")
            graph.append(
                f"[1:v]trim=end_frame={frames},"
                f"setpts=PTS-STARTPTS,fps={FPS},"
                f"format=yuv420p[head]")
            graph.append(
                f"[tail][head]xfade=transition={tname}:"
                f"duration={tduration:.3f}:offset=0[out]")
            media.call(
                [ffmpeg,"-hide_banner","-v","error","-nostdin",
                 "-n","-protocol_whitelist","file,pipe",
                 "-i",prev,"-protocol_whitelist","file,pipe",
                 "-i",src,"-filter_complex",";".join(graph),
                 "-map","[out]","-frames:v",str(frames),
                 "-r",str(FPS),*encode,"-an",dst],
                timeout=600)
        # Head encodes are independent NVENC sessions (cap
        # 3, as segment renders); copies are plain IO.
        workers=min(3,len(pieces))
        if workers>1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(make_piece,enumerate(pieces)))
        else:
            for item in enumerate(pieces):
                make_piece(item)
        for path in piece_paths:
            media.verify_candidate(path)
        lst=media.prepare_candidate(piece_dir/"pieces.ffconcat")
        with lst.open("x",encoding="ascii") as f:
            f.write("ffconcat version 1.0\n")
            for path in piece_paths:
                f.write(f"file '{path.name}'\n")
        # Audio: same acrossfade chain + music mix as the
        # xfade assemble, from the segment files themselves.
        parts=[]
        for i in range(len(segments)):
            parts.append(f"[{i+1}:a]aresample=48000,"
                         f"aformat=channel_layouts=stereo[a{i}]")
        current_a="a0"
        cumulative=lengths[0]/FPS
        for i,(tname,tduration) in enumerate(transitions,start=1):
            if tname is None:
                parts.append(f"[{current_a}][a{i}]concat=n=2:"
                             f"v=0:a=1[xa{i}]")
            else:
                parts.append(f"[{current_a}]apad=whole_dur="
                             f"{cumulative+tduration:.3f}[pa{i}]")
                parts.append(f"[pa{i}][a{i}]acrossfade="
                             f"d={tduration:.3f}:c1=tri:c2=tri"
                             f"[xa{i}]")
            current_a=f"xa{i}"
            cumulative+=lengths[i]/FPS
        music_index=len(segments)+1
        parts+=_game_music_mix_parts(current_a,music_index,plan,d)
        candidate=media.prepare_candidate(root/"candidate.mp4")
        inputs=["-f","concat","-safe","1",
                "-protocol_whitelist","file,pipe","-i",lst]
        for name in segments:
            inputs+=["-protocol_whitelist","file,pipe",
                     "-i",root/name]
        inputs+=["-ss",f"{start:.9f}",
                 "-protocol_whitelist","file,pipe","-i",music]
        progress("場面遷移だけ再エンコードし、残りはコピーで"
                 "結合中（smart-cut）")
        media.call(
            [ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
             *inputs,"-filter_complex",";".join(parts),
             "-map","0:v:0","-map","[a]","-t",d,
             "-c:v","copy","-c:a","aac","-b:a","320k",
             "-ar","48000","-ac","2",
             "-movflags","+faststart",candidate],
            timeout=1200,progress_fraction=progress_fraction,
            total_seconds=float(d)
            if progress_fraction is not None else None)
        media.verify_candidate(candidate,expected_seconds=float(d),
                               ffprobe=ffprobe,tolerance=0.15)
        qa=media.verify_output(candidate,n,ffmpeg,ffprobe,aspect)
    finally:
        # Pieces are intermediates; the counts in QA are the
        # record.  (Also runs on failure, before the xfade
        # fallback reuses the root.)
        for path in piece_paths:
            path.unlink(missing_ok=True)
        (piece_dir/"pieces.ffconcat").unlink(missing_ok=True)
    qa["music_and_game_mix"]=\
        "original_recording_audio_plus_continuous_music"
    qa["gpu_filter_execution"]="NOT_USED"
    qa["video_encoder"]=segment_encoder
    qa["assemble_encoder"]="smartcut_copy"
    qa["assemble_encoder_profile"]=profile_name
    qa["assemble_gpu_decode"]=False
    qa["audio_fade_out_seconds"]=_finale_audio_fade_seconds(plan)
    qa["transitions"]=[name for name,_ in transitions]
    qa["smartcut"]={
        "video_track_timescale":SMARTCUT_VIDEO_TRACK_TIMESCALE,
        "pieces":len(pieces),
        "reencoded_frames":reencoded,
        "copied_frames":copied,
        "total_frames":n,
        "seconds":round(time.monotonic()-_t0,3)}
    return candidate,qa


def _assemble_xfade(root,segments,music,plan,start,ffmpeg,ffprobe,progress,
                    transitions,draft=False,aspect=ASPECT_HORIZONTAL,
                    progress_fraction=None):
    """Join segments with per-scene xfade transitions.

    Total duration and every kill/beat position are preserved: the
    outgoing segment's tail is freeze-padded by the transition
    duration and xfade starts exactly at the original boundary, so
    the blend covers only the incoming shot's pre-roll.  Game audio
    is padded and acrossfaded the same way; music stays continuous.
    fix36-B: the freeze-padded tail drifts in slowly
    (TRANSITION_TAIL_DRIFT, smoothstep, tail frames only) instead
    of sitting frozen under the longer dissolve, a weak tmix runs
    only inside each blend window, and the final mix fades out
    with the finale picture fade (_audio_fade_filter).
    """
    root=Path(root)
    n=plan["duration_frames"]; d=sec(n)
    shots=plan["shots"]
    durations=[(shot["output_end"]-shot["output_start"])/FPS
               for shot in shots]
    parts=[]
    for i in range(len(segments)):
        parts.append(f"[{i}:v]setpts=PTS-STARTPTS,fps={FPS},"
                     f"format=yuv420p[v{i}]")
        parts.append(f"[{i}:a]aresample=48000,"
                     f"aformat=channel_layouts=stereo[a{i}]")
    current_v, current_a = "v0", "a0"
    cumulative = durations[0]
    blend_windows=[]
    for i,(name,duration) in enumerate(transitions, start=1):
        if name is None:
            parts.append(f"[{current_v}][v{i}]concat=n=2:v=1:a=0[xv{i}]")
            parts.append(f"[{current_a}][a{i}]concat=n=2:v=0:a=1[xa{i}]")
        else:
            # Freeze-pad, then split so ONLY the padded tail is
            # resampled by the drift zoom; the real footage
            # (trim=end) passes through untouched.  fps=60 after
            # the concat restores the 1/60 timebase xfade needs
            # (concat emits 1/1000000; measured on synthetic
            # data, frame count stays exact).
            parts.append(f"[{current_v}]tpad=stop_mode=clone:"
                         f"stop_duration={duration:.3f}[pad{i}]")
            parts.append(f"[pad{i}]split[pm{i}][pt{i}]")
            parts.append(f"[pm{i}]trim=end={cumulative:.3f},"
                         f"setpts=PTS-STARTPTS[pmain{i}]")
            parts.append(
                f"[pt{i}]trim=start={cumulative:.3f},"
                f"setpts=PTS-STARTPTS[ptail{i}raw]")
            parts+=_drift_tail_parts(f"ptail{i}raw",duration,
                                     f"pt{i}",out=f"ptail{i}")
            parts.append(f"[pmain{i}][ptail{i}]concat=n=2:v=1:a=0,"
                         f"fps={FPS}[pv{i}]")
            parts.append(f"[pv{i}][v{i}]xfade=transition={name}:"
                         f"duration={duration:.3f}:"
                         f"offset={cumulative:.3f}[xv{i}]")
            parts.append(f"[{current_a}]apad=whole_dur="
                         f"{cumulative+duration:.3f}[pa{i}]")
            parts.append(f"[pa{i}][a{i}]acrossfade=d={duration:.3f}"
                         f":c1=tri:c2=tri[xa{i}]")
            blend_windows.append((cumulative,cumulative+duration))
        current_v, current_a = f"xv{i}", f"xa{i}"
        cumulative += durations[i]
    # fix44: no tmix inside the scene blend either (same
    # mosaic-like ghosting as the cutaway switch).
    parts+=_game_music_mix_parts(current_a,len(segments),plan,d)
    candidate=media.prepare_candidate(root/"candidate.mp4")
    # fix35-A: xfade re-encodes, so it follows the NVENC profile
    # already adopted upstream (segment rendering / policy
    # resolution probed it) with GPU decode on the segment inputs
    # and a CPU-decode retry.  Assemble never probes by itself:
    # the encoder policy lives in production, and a "cpu" policy
    # (which never probes) must not be overridden here.  Draft
    # stays libx264 (ENCODE_DRAFT comment: preview must not
    # depend on a GPU).
    profile_name=(None if draft
                  else media.cached_nvenc_profile_name(ffmpeg))
    nvenc_args=media.nvenc_encode_args(ffmpeg) if profile_name else None
    gpu=_gpu_decode_args("h264_nvenc" if nvenc_args else "libx264",
                         draft=draft)
    if nvenc_args:
        encode=[*nvenc_args,"-r",str(FPS)]
        if not draft:
            # fix44 mosaic対策: a dissolve carries two scenes at
            # once, so the cap starved exactly the blend frames
            # (block noise at the switch).  fix46: assemble is
            # the second encode, so it gets 40M headroom over
            # the 35M segment cap.
            encode=_raise_maxrate(encode,"60M","120M")
    else:
        encode=["-c:v","libx264","-preset",
                "ultrafast" if draft else "fast",
                # fix44: assemble CRF 23 -> 21; fix46 -> 18
                # (second encode of already-encoded segments;
                # blends and fine detail block first).
                "-crf","28" if draft else "16",
                "-pix_fmt","yuv420p","-r",str(FPS)]
    if blend_windows and not draft:
        # Force an I-frame at each blend start so the dissolve
        # never has to predict a new scene from the old one
        # across a 60-frame GOP (the other half of the mosaic).
        frames="+".join(f"eq(n,{round(lo*FPS)})"
                        for lo,_hi in blend_windows)
        encode+=["-force_key_frames",f"expr:{frames}"]
    inputs=[]
    for name in segments:
        inputs += [*gpu,"-protocol_whitelist","file,pipe","-i",root/name]
    inputs += ["-ss",f"{start:.9f}","-protocol_whitelist","file,pipe",
               "-i",music]
    progress("場面遷移（xfade）と連続BGMを合成中")
    gpu_used=_call_with_gpu_decode(
        [ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
         *inputs,"-filter_complex",";".join(parts),
         "-map",f"[{current_v}]","-map","[a]","-t",d,
         *encode,
         "-c:a","aac","-b:a","320k","-ar","48000","-ac","2",
         "-movflags","+faststart",candidate],candidate,
        gpu_decode=bool(gpu),
        progress_fraction=progress_fraction,
        total_seconds=float(d) if progress_fraction is not None
        else None)
    assemble_encoder="h264_nvenc" if nvenc_args else "libx264"
    media.verify_candidate(candidate,expected_seconds=float(d),
                           ffprobe=ffprobe,tolerance=0.15)
    if draft:
        info=media.probe(candidate,ffprobe)
        v=media.stream(info,"video"); vd=media.duration(info,"video")
        return candidate,{"status":"DRAFT","frames":round(vd*FPS),
            "fps":60.0,"video_seconds":vd,
            "audio_seconds":media.duration(info,"audio"),
            "width":v.get("width"),"height":v.get("height"),
            "music_and_game_mix":
                "original_recording_audio_plus_continuous_music",
            "gpu_filter_execution":"NOT_USED",
            "video_encoder":assemble_encoder,
            "assemble_encoder":assemble_encoder,
            "assemble_encoder_profile":profile_name,
            "assemble_gpu_decode":gpu_used,
            "audio_fade_out_seconds":_finale_audio_fade_seconds(plan),
            "transitions":[name for name,_ in transitions]}
    qa=media.verify_output(candidate,n,ffmpeg,ffprobe,aspect)
    qa["music_and_game_mix"]="original_recording_audio_plus_continuous_music"
    qa["gpu_filter_execution"]="NOT_USED"
    qa["video_encoder"]=assemble_encoder
    qa["assemble_encoder"]=assemble_encoder
    qa["assemble_encoder_profile"]=profile_name
    qa["assemble_gpu_decode"]=gpu_used
    qa["audio_fade_out_seconds"]=_finale_audio_fade_seconds(plan)
    qa["transitions"]=[name for name,_ in transitions]
    return candidate,qa


# fix56 self-scorer, first step (perfect-10 P0): record the
# measurable quality facts into the QA diagnostics and judge
# pass/fail against the central targets.  What can be derived
# from the plan + assemble QA without an extra decode pass is
# measured here (highlight 3D share, finale afterglow, kill
# gaps, loudness); pixel/audio measurements that need a decode
# (mean luma, saturation, LRA, duplicate-frame ratio of the
# finished file, HUD residue, occupancy) are recorded as
# NOT_MEASURED with their targets, never invented.  There is
# deliberately no regeneration loop in assemble: re-joining the
# same segments cannot change any of these numbers -- a failed
# gate needs a re-plan / re-film decision upstream (max 3
# attempts there), which is the next step, not a silent retry
# here.  The gate never stops production by itself.
QUALITY_TARGETS={
    "highlight_3d_share_min":0.50,
    "finale_afterglow_seconds_min":0.30,
    "duplicate_frame_ratio_max":0.005,
    "mean_luma":[85,105],
    "saturation_index":[0.35,0.45],
    "r_b_ratio":[1.05,1.15],
    "lra_lu_min":6.0,
    "loudness_lufs":[-15.0,-13.0],
    "subject_occupancy":[0.25,0.35],
}


def _quality_diagnostics(plan,qa):
    """Plan/QA-derived measurements for the self-scorer."""
    shots=plan.get("shots") or [] if isinstance(plan,dict) else []
    rows=[]
    kill_frames=[]
    for shot in shots:
        try:
            n=shot["output_end"]-shot["output_start"]
            ranges=cutaway_ranges(shot)
        except Exception:
            continue
        share=(sum(b-a for a,b in ranges)/n) if n>0 else 0.
        rows.append({
            "shot_id":shot.get("shot_id"),
            "highlight":is_highlight_shot(shot),
            "cutaway_3d_share":round(share,4),
            "recording_crop_zoom":RECORDING_CROP_ZOOM,
        })
        for event in shot.get("events") or ():
            if isinstance(event,dict) \
                    and event.get("role")=="kill" \
                    and type(event.get("output_frame")) is int:
                kill_frames.append(event["output_frame"])
    kill_frames.sort()
    gaps=[round((b-a)/FPS,3)
          for a,b in zip(kill_frames,kill_frames[1:])]
    afterglow=None
    if shots and isinstance(shots[-1],dict) \
            and shots[-1].get("finale_tail"):
        last=shots[-1]
        n=last["output_end"]-last["output_start"]
        fade_start,_=_finale_fade_window(last,n)
        kills=[e["output_frame"]-last["output_start"]
               for e in last.get("events") or ()
               if isinstance(e,dict)
               and type(e.get("output_frame")) is int]
        if kills:
            afterglow=round((fade_start-max(kills))/FPS,3)
    return {
        "targets":dict(QUALITY_TARGETS),
        "shots":rows,
        "kill_gap_seconds":gaps,
        "finale_afterglow_seconds":afterglow,
        "loudness_lufs":(qa or {}).get("loudness_lufs"),
        "not_measured":["mean_luma","saturation_index","r_b_ratio",
                        "lra_lu","duplicate_frame_ratio",
                        "hud_residue","subject_occupancy"],
    }


def _quality_gate(plan,qa):
    """Pass/fail judgment over _quality_diagnostics.

    Only measured facts are judged; NOT_MEASURED items are
    listed, never passed by default.  ``passed`` is True only
    when every measured check passes (unmeasured items do not
    fail the gate, but ``complete`` stays False until a decode
    measurement pass exists)."""
    diag=_quality_diagnostics(plan,qa)
    checks=[]
    for row in diag["shots"]:
        if row["highlight"]:
            checks.append({
                "name":f"highlight_3d_share:{row['shot_id']}",
                "value":row["cutaway_3d_share"],
                "target":QUALITY_TARGETS["highlight_3d_share_min"],
                "passed":row["cutaway_3d_share"]
                    >=QUALITY_TARGETS["highlight_3d_share_min"],
            })
    if diag["finale_afterglow_seconds"] is not None:
        checks.append({
            "name":"finale_afterglow_seconds",
            "value":diag["finale_afterglow_seconds"],
            "target":QUALITY_TARGETS[
                "finale_afterglow_seconds_min"],
            "passed":diag["finale_afterglow_seconds"]
                >=QUALITY_TARGETS["finale_afterglow_seconds_min"],
        })
    loud=diag["loudness_lufs"]
    if isinstance(loud,(int,float)):
        lo,hi=QUALITY_TARGETS["loudness_lufs"]
        checks.append({
            "name":"loudness_lufs","value":loud,
            "target":[lo,hi],"passed":lo<=loud<=hi})
    return {
        "passed":all(c["passed"] for c in checks),
        "complete":False,
        "checks":checks,
        "not_measured":diag["not_measured"],
        "diagnostics":diag,
        "regeneration":"not_attempted_in_assemble",
    }


def assemble(root,segments,music,plan,start,ffmpeg,ffprobe,progress,draft=False,aspect=ASPECT_HORIZONTAL,progress_fraction=None,segment_encoder=None):
    """Join segments; xfade variety in auto mode, concat otherwise.

    An xfade failure (old FFmpeg build, odd segment) falls back to
    the concat join and records it in QA instead of stopping the
    production.  fix35-A: the xfade re-encode uses the NVENC
    profile adopted upstream when there is one (GPU decode with
    CPU-decode retry); the concat join copies video, so it needs
    no GPU.  QA records assemble_encoder / assemble_encoder_
    profile / assemble_gpu_decode either way.

    fix63: with transitions, a known uniform segment encoder
    and no draft, the smart-cut join is tried first (only the
    dissolve heads re-encode, the rest stream-copies -- see
    _assemble_smartcut); any ineligibility/failure falls back
    to the full xfade re-encode and records why in
    qa["smartcut_skipped"]."""
    transitions=_plan_transitions(plan) if isinstance(plan,dict) else None
    _join_t0=time.monotonic()
    smartcut_skipped=None
    if transitions and _ffmpeg_has_filter(ffmpeg,"xfade"):
        candidate=qa=None
        if not draft and segment_encoder in ("libx264","h264_nvenc"):
            try:
                candidate,qa=_assemble_smartcut(
                    root,segments,music,plan,start,ffmpeg,ffprobe,
                    progress,transitions,aspect,segment_encoder,
                    progress_fraction=progress_fraction)
            except media.MediaError as exc:
                smartcut_skipped=str(exc)[:300]
                candidate=qa=None
        if candidate is None:
            try:
                candidate,qa=_assemble_xfade(
                    root,segments,music,plan,start,ffmpeg,ffprobe,progress,
                    transitions,draft=draft,aspect=aspect,
                    progress_fraction=progress_fraction)
            except media.MediaError:
                candidate,qa=_assemble_concat(
                    root,segments,music,plan,start,ffmpeg,ffprobe,progress,
                    draft=draft,aspect=aspect,
                    progress_fraction=progress_fraction)
                qa["transition_fallback"]="concat"
        if smartcut_skipped:
            qa["smartcut_skipped"]=smartcut_skipped
    else:
        candidate,qa=_assemble_concat(
            root,segments,music,plan,start,ffmpeg,ffprobe,progress,
            draft=draft,aspect=aspect,progress_fraction=progress_fraction)
    join_seconds=round(time.monotonic()-_join_t0,3)
    # fix36-E QA: which FFmpeg pair tools() chose (candidates,
    # NVENC probe outcomes, generation mismatch) and whether a
    # LUT graded the segments.  Reading the selection never probes.
    loudness_seconds=None
    if not draft:
        _loud_t0=time.monotonic()
        # fix63: verify_output already measured loudness on
        # this exact candidate during its decode pass.
        qa.update(media.correct_loudness(
            candidate,ffmpeg,measured=qa.get("loudness_lufs")))
        loudness_seconds=round(time.monotonic()-_loud_t0,3)
    qa["phase_seconds"]={
        "assemble_join_seconds":join_seconds,
        "assemble_path":qa.get("assemble_encoder"),
        "loudness_seconds":loudness_seconds}
    selection=media.tool_selection_detail()
    if selection:
        qa["ffmpeg_selection"]=selection
    qa["grade_lut"]=find_grade_lut()
    # fix56 self-scorer record (diagnostics + pass/fail; see
    # _quality_gate).  Recording only: a failed gate does not
    # stop or silently regenerate the production here.
    try:
        qa["quality_gate"]=_quality_gate(plan,qa)
    except Exception:
        qa["quality_gate"]={"passed":False,"complete":False,
                            "checks":[],
                            "not_measured":["quality_gate_error"],
                            "regeneration":
                                "not_attempted_in_assemble"}
    return candidate,qa

