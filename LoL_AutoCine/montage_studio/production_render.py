"""Normalized FFmpeg segments, event-protected camera cutaways and media QA."""
from __future__ import annotations

import json
import math
from fractions import Fraction
from pathlib import Path
import re

from . import media
from .direction import validate_style
from .planner import FPS, PlanError

NORMALIZE=("fps=60,scale=1920:1080:force_original_aspect_ratio=decrease:"
           "force_divisible_by=2,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")
NORMALIZE_DRAFT=("fps=60,scale=960:540:force_original_aspect_ratio=decrease:"
                 "force_divisible_by=2,pad=960:540:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")
ENCODE=["-c:v","libx264","-preset","fast","-crf","17","-threads","4",
        "-pix_fmt","yuv420p","-g","60","-keyint_min","60","-sc_threshold","0","-bf","0",
        "-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000","-ac","2"]
# NVENC (Trial encoder_args, ported): same tail as ENCODE so only the
# codec head differs. CQ 18 is roughly comparable to CRF 17 for game
# footage (Trial comment, effects.py:694-695). -r is not added: the
# NORMALIZE fps=60 filter already fixes the frame rate, same as ENCODE.
ENCODE_NVENC=["-c:v","h264_nvenc","-preset","p5","-tune","hq","-rc","vbr",
              "-cq","18","-b:v","0","-threads","4",
              "-pix_fmt","yuv420p","-g","60","-keyint_min","60","-sc_threshold","0","-bf","0",
              "-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000","-ac","2"]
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


def sec(n): return f"{n/FPS:.9f}"


def protected_ranges(shot):
    """Keep original gameplay during every paired event ±0.28/0.32 seconds."""
    n=shot["output_end"]-shot["output_start"]
    ranges=[]
    for event in shot["events"]:
        at=event["output_frame"]-shot["output_start"]
        if type(at) is not int or not 0<=at<n:
            raise media.MediaError("event frame outside shot")
        lo=max(0,at-17);hi=min(n,at+20)
        if ranges and lo<=ranges[-1][1]:
            ranges[-1]=(ranges[-1][0],max(hi,ranges[-1][1]))
        else:
            ranges.append((lo,hi))
    return ranges


def cutaway_ranges(shot):
    n=shot["output_end"]-shot["output_start"]
    keep=protected_ranges(shot); out=[];cursor=0
    for a,b in keep:
        if a-cursor>=12:out.append((cursor,a))
        cursor=b
    if n-cursor>=12:out.append((cursor,n))
    return out


def effect_filter(style,shot):
    settings=validate_style(style)
    grade,accent=settings["grade"],settings["accent"]
    name=settings["style"]
    # No time remapping, flashing, shake, arbitrary expressions from model,
    # or unsupported generation of skill coordinates. A soft single light
    # pulse at the anchor and at most two-frame trailing motion.
    vf=f"eq=contrast={1+.12*grade:.6f}:saturation={1+.10*grade:.6f}"
    if name!="clean" and accent>0:
        t=(shot["anchor_output"]-shot["output_start"])/FPS
        vf+=f":brightness='{.045*accent:.6f}*max(0,1-abs(t-{t:.9f})/0.16)':eval=frame"
    if name=="cinematic":
        vf+=",unsharp=5:5:0.18:5:5:0.0"
    if name=="impact" and accent>0:
        # Tiny temporal blend after impact, not an inferred object trail.
        vf+=f",tmix=frames=2:weights='1 4':enable='between(t,{t+.04:.9f},{t+.16:.9f})'"
    return vf


def render_segment(source,shot,dst,ffmpeg,style,*,capture=None,capture_audio=None,capture_audio_offset=0.,draft=False,encoder="libx264"):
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

    The filmed MP4 starts at the shot start (validate_take checks its
    duration against the shot length, allowing up to 6 extra frames);
    the shared trim=end_frame={n} drops any overshoot, so no -ss seek
    is applied to the video input.

    Draft preview (draft=True): same shots, same effects, same audio
    mix as the full render, but at 960x540 with ultrafast/CRF 28
    (NORMALIZE_DRAFT / ENCODE_DRAFT). The draft is a timing/composition
    check, not a quality judgement; draft=False (the default) is
    byte-identical to the previous behaviour.

    Encoder: `encoder` is "libx264" (default) or "h264_nvenc".
    Draft is always libx264, whatever `encoder` says (preview must not
    depend on a GPU). Returns the encoder actually used. The policy
    resolution (auto/nvenc/cpu) and the NVENC->libx264 retry live in
    render_checked, not here; this function renders with exactly the
    encoder it is given, and raises MediaError on an unknown one.
    """
    if encoder not in ("libx264","h264_nvenc"):
        raise media.MediaError("エンコーダの指定が不正です")
    if draft:
        encoder="libx264"
    normalize=NORMALIZE_DRAFT if draft else NORMALIZE
    encode=ENCODE_DRAFT if draft else (ENCODE_NVENC if encoder=="h264_nvenc" else ENCODE)
    n=shot["output_end"]-shot["output_start"];d=sec(n)
    if n<1:raise media.MediaError("invalid segment length")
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
        args=[ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
              "-protocol_whitelist","file,pipe","-i",capture,
              "-ss",f"{offset:.9f}","-protocol_whitelist","file,pipe","-i",capture_audio]
        graph=(f"[0:v:0]{normalize},trim=end_frame={n},setpts=PTS-STARTPTS[v];"
               f"[v]"+effect_filter(style,shot)+"[outv];"
               f"[1:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
               f"apad,atrim=duration={d},asetpts=PTS-STARTPTS[outa]")
        args+=["-filter_complex_threads","2","-filter_complex",graph,"-map","[outv]","-map","[outa]",
               "-t",d,"-r","60","-fps_mode","cfr",*encode,dst]
        media.call(args,timeout=1200)
        return encoder
    source=media.local_file(source)
    args=[ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-ss",sec(shot["source_start"]),
          "-protocol_whitelist","file,pipe","-i",source]
    graph=f"[0:v:0]{normalize},trim=end_frame={n},setpts=PTS-STARTPTS[game];"
    use_camera=bool(capture is not None)
    if use_camera:
        capture=media.local_file(capture)
        ranges=cutaway_ranges(shot)
        if not ranges:raise media.MediaError("No safe camera cutaway interval")
        args+=["-protocol_whitelist","file,pipe","-i",capture]
        cond="+".join(f"gte(t,{sec(a)})*lt(t,{sec(b)})" for a,b in ranges)
        graph+=(f"[1:v:0]{normalize},trim=end_frame={n},setpts=PTS-STARTPTS[cam];"
                f"[game][cam]overlay=shortest=1:eof_action=endall:enable='{cond}'[v];")
        start="[v]"
    else:start="[game]"
    graph+=start+effect_filter(style,shot)+"[outv];"
    graph+=(f"[0:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,"
            f"apad,atrim=duration={d},asetpts=PTS-STARTPTS[outa]")
    args+=["-filter_complex_threads","2","-filter_complex",graph,"-map","[outv]","-map","[outa]",
           "-t",d,"-r","60","-fps_mode","cfr",*encode,dst]
    media.call(args,timeout=1200)
    return encoder


def verify_segment(path,frames,ffmpeg,ffprobe):
    info=media.probe(path,ffprobe,count=True)
    v,a=media.stream(info,"video"),media.stream(info,"audio")
    try:
        real=int(v["nb_read_frames"])
        fps=float(Fraction(v["avg_frame_rate"]))
        vd,ad=media.duration(info,"video"),media.duration(info,"audio")
    except (KeyError,ValueError,ZeroDivisionError) as exc:
        raise media.MediaError("segment timing readback unavailable") from exc
    if not (real==frames and abs(fps-FPS)<.03 and abs(vd-frames/FPS)<=.025 and
            abs(ad-frames/FPS)<=.035 and v.get("codec_name")=="h264" and
            v.get("pix_fmt")=="yuv420p" and v.get("width")==1920 and v.get("height")==1080 and
            a.get("codec_name")=="pcm_s16le" and a.get("sample_rate")=="48000" and a.get("channels")==2):
        raise media.MediaError("segment frame/codec/audio duration HOLD")
    q=media.call([ffmpeg,"-hide_banner","-v","info","-nostdin","-xerror","-protocol_whitelist","file,pipe",
                  "-i",path,"-map","0:v:0","-an","-vf",
                  "fps=10,scale=160:90,blackdetect=d=0.3:pix_th=0.10:pic_th=0.98,freezedetect=n=-55dB:d=0.7",
                  "-f","null","-"],timeout=1200)
    log=q.stderr.decode("utf-8","replace")
    if re.search(r"black_duration:\s*(?:\d+\.?\d*)",log):
        raise media.MediaError("segment sustained black frame HOLD")
    return {"frames":real,"fps":fps,"video_seconds":vd,"audio_seconds":ad,
            "black_detected":False,"freeze_candidate":"freeze_start" in log,
            "visual_subject_qa":"NOT_RUN"}


def verify_segment_light(path,frames,ffprobe):
    """Light readback for a draft segment: frame count / fps / duration
    / codec only. No black-frame or freeze detection (a draft is a
    timing check, and the slow second FFmpeg pass would defeat the
    point of a fast draft). Expects 960x540, not 1920x1080."""
    info=media.probe(path,ffprobe,count=True)
    v,a=media.stream(info,"video"),media.stream(info,"audio")
    try:
        real=int(v["nb_read_frames"])
        fps=float(Fraction(v["avg_frame_rate"]))
        vd,ad=media.duration(info,"video"),media.duration(info,"audio")
    except (KeyError,ValueError,ZeroDivisionError) as exc:
        raise media.MediaError("draft segment timing readback unavailable") from exc
    if not (real==frames and abs(fps-FPS)<.03 and abs(vd-frames/FPS)<=.025 and
            abs(ad-frames/FPS)<=.035 and v.get("codec_name")=="h264" and
            v.get("pix_fmt")=="yuv420p" and v.get("width")==960 and v.get("height")==540 and
            a.get("codec_name")=="pcm_s16le" and a.get("sample_rate")=="48000" and a.get("channels")==2):
        raise media.MediaError("draft segment frame/codec/audio duration HOLD")
    return {"frames":real,"fps":fps,"video_seconds":vd,"audio_seconds":ad,
            "black_detected":False,"freeze_candidate":False,
            "visual_subject_qa":"NOT_RUN"}


def render_checked(source,shot,root,filename,ffmpeg,ffprobe,style,*,capture=None,capture_audio=None,capture_audio_offset=0.,draft=False,encoder_policy="auto"):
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
    libx264: the policy is ignored and no probe runs.
    """
    style=validate_style(style)
    n=shot["output_end"]-shot["output_start"]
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
            try:
                rendered=render_segment(source,shot,candidate,ffmpeg,actual,capture=capture,
                                        capture_audio=capture_audio,capture_audio_offset=capture_audio_offset,
                                        draft=draft,encoder=enc)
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
            qa=(verify_segment_light(candidate,n,ffprobe) if draft
                else verify_segment(candidate,n,ffmpeg,ffprobe))
        except media.MediaError:
            if candidate.exists():candidate.unlink()
            if index or style==fallback:raise
            continue
        # Candidate is private to this new work directory.
        candidate.rename(dest)
        # The fallback flag describes the successful render only: True
        # when NVENC was selected but this segment was saved by the
        # libx264 retry. A failed NVENC attempt on an earlier style
        # does not mark a later NVENC success as a fallback.
        return {"style_requested":style,"style_rendered":actual,"automatic_repair":index==1,"qa":qa,
                "encoder":rendered,"encoder_fallback":encoder=="h264_nvenc" and rendered=="libx264"}
    raise media.MediaError("segment HOLD")


def assemble(root,segments,music,plan,start,ffmpeg,ffprobe,progress,draft=False):
    """Join rendered segments and mix the continuous music track.

    Draft preview (draft=True): identical join and mix, but the final
    objective QA (verify_output, 1080p/h264/aac checks) is skipped --
    a 540p draft cannot pass it. Returns a light qa dict with
    status "DRAFT" instead. draft=False is the previous behaviour.
    """
    n=plan["duration_frames"];d=sec(n)
    # Fixed safe filenames only, 0-based sequential segment ordering.
    if len(segments)!=len(plan["shots"]):raise media.MediaError("segment count mismatch")
    for i,name in enumerate(segments):
        if name!=f"segment-{i:04d}.mov":
            raise media.MediaError("invalid segment name")
    lst=root/"segments.ffconcat"
    with lst.open("x",encoding="ascii") as f:
        f.write("ffconcat version 1.0\n")
        for name,shot in zip(segments,plan["shots"]):
            f.write(f"file '{name}'\nduration {sec(shot['output_end']-shot['output_start'])}\n")
    candidate=root/"candidate.mp4"
    ag=("[0:a]aresample=48000,aformat=channel_layouts=stereo,volume=0.64[g];"
        f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={d},asetpts=PTS-STARTPTS,volume=0.32[m];"
        "[g][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        "alimiter=limit=0.94:latency=1[a]")
    progress("連続BGMと実プレイ音を合成中")
    media.call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-f","concat","-safe","1",
                "-protocol_whitelist","file,pipe","-i",lst,"-ss",f"{start:.9f}",
                "-protocol_whitelist","file,pipe","-i",music,"-filter_complex",ag,
                "-map","0:v:0","-map","[a]","-t",d,"-c:v","copy","-c:a","aac","-b:a","320k",
                "-ar","48000","-ac","2","-movflags","+faststart",candidate],timeout=1200)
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
            "video_encoder":"libx264"}
        return candidate,qa
    qa=media.verify_output(candidate,n,ffmpeg,ffprobe)
    qa["music_and_game_mix"]="original_recording_audio_plus_continuous_music"
    qa["gpu_filter_execution"]="NOT_USED"
    qa["video_encoder"]="libx264"
    return candidate,qa
