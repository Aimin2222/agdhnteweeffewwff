"""Local FFmpeg render and objective QA. No changes to existing AutoCine recorder."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from fractions import Fraction
from pathlib import Path

import numpy as np

from .planner import FPS, PlanError
from .music import analyze_pcm


class MediaError(RuntimeError):
    pass


def _finite_number(value, label):
    """Boundary check: a real finite number (bool/nan/inf/'' rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not np.isfinite(value):
        raise MediaError(f"{label}が不正です（有限の数値が必要です）")
    return float(value)


def prepare_candidate(path):
    """Delete a stale render candidate before drawing (fix26-8).

    FFmpeg is always called with ``-n`` (never overwrite), so a
    leftover candidate/segment from an earlier attempt would either
    block the render or -- worse -- be mistaken for the fresh output.
    Candidates are private work files (segment tries, candidate.mp4,
    thumbnails, draft segments), never the user's final output:
    those stay create-only and are never passed here. A directory at
    the candidate path is an error, not something to remove.
    Returns the Path to draw to.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        raise MediaError("描画先のパスが空です")
    p = Path(path)
    if p.is_dir() and not p.is_symlink():
        raise MediaError(f"描画先がフォルダになっています：{p}")
    if p.is_symlink() or p.exists():
        try:
            p.unlink()
        except OSError as exc:
            raise MediaError(
                f"古い描画候補を削除できませんでした：{p}（{exc}）。"
                "このファイルを手で削除してから再実行してください") from exc
    if p.exists() or p.is_symlink():
        raise MediaError(f"古い描画候補が残っています：{p}")
    return p


def verify_candidate(path, *, min_bytes=1, expected_seconds=None,
                     ffprobe=None, tolerance=0.15):
    """Verify a freshly drawn candidate really exists (fix26-8).

    Existence + non-trivial size always; when ``expected_seconds``
    and ``ffprobe`` are given, the probed duration must also match,
    so a stale/short file can never pass as the new render.
    Returns the file size in bytes.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        raise MediaError("描画結果のパスが空です")
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise MediaError(f"描画結果がありません：{p}")
    size = p.stat().st_size
    if size < max(1, int(min_bytes)):
        raise MediaError(
            f"描画結果が小さすぎます：{p}（{size}バイト）。"
            "描画に失敗した可能性があります")
    if expected_seconds is not None:
        expected = _finite_number(expected_seconds, "描画結果の尺")
        if expected <= 0:
            raise MediaError("描画結果の尺が不正です")
        if ffprobe:
            actual = duration(probe(p, ffprobe))
            if abs(actual - expected) > tolerance:
                raise MediaError(
                    f"描画結果の尺が合いません：{p}"
                    f"（実長{actual:.2f}秒／予定{expected:.2f}秒）")
    return size


def escape_filter_path(path):
    """Escape a filesystem path for embedding in an FFmpeg filtergraph
    option value, e.g. ``drawtext=fontfile='<result>'`` (fix26-11).

    The value sits inside single quotes in the graph, but FFmpeg
    still treats ``: ' \\ , ; [ ] =`` specially across its two
    parsing levels, so each is backslash-escaped (verified against
    the real FFmpeg with a font whose name contains all of them).
    Windows drive paths keep forward slashes (``C\\:/Windows/...``),
    the form drawtext accepts there; a backslash in a POSIX file
    name is escaped, not turned into a separator. Empty paths and
    control characters (newline etc.) are rejected outright.
    """
    if path is None:
        raise MediaError("フィルタに埋め込むパスが空です")
    text = str(path)
    if not text.strip():
        raise MediaError("フィルタに埋め込むパスが空です")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in text):
        raise MediaError("フィルタに埋め込むパスに制御文字が含まれています")
    if os.name == "nt" or (len(text) >= 3 and text[1] == ":"
                           and text[2] in "\\/"):
        text = text.replace("\\", "/")
    return "".join("\\" + ch if ch in "\\':,;[]=" else ch for ch in text)


def local_file(value, suffixes=None):
    # A local regular file only; no URL/protocol or implicit shell expansion.
    if value is None or (isinstance(value, str) and not value.strip()):
        raise MediaError("素材ファイルのパスが空です")
    if not isinstance(value,(str,os.PathLike)) or str(value).startswith(("//","\\\\")) or "://" in str(value):
        raise MediaError("only local filesystem paths are supported")
    p=Path(value).expanduser()
    if not p.is_file() or p.is_symlink():
        raise MediaError("素材は既存のローカル通常ファイルを指定してください")
    p=p.resolve(strict=True)
    if suffixes and p.suffix.lower() not in suffixes:
        raise MediaError(f"未対応のファイル拡張子: {p.suffix}")
    return p


def _gpu_cache_tools():
    """Return (ffmpeg, ffprobe) from the verified GPU cache, or None.

    The GPU setup (tools/setup_gpu_ffmpeg.py) installs ffmpeg.exe and
    ffprobe.exe into tools/bin/ffmpeg_gpu/<archive-sha256>/ with an
    installed.json recording both binaries' SHA256. Only a fully
    verified pair is returned: a half pair (ffmpeg without ffprobe, a
    ffprobe whose SHA does not match installed.json, or a cache without
    a recorded ffprobe SHA) falls through to the next lookup. Never
    raises and never downloads; a missing/unreadable cache is None.
    """
    try:
        from core.gpu_binary import verified_gpu_binary
    except Exception:
        return None
    try:
        ffmpeg = verified_gpu_binary()
    except Exception:
        return None
    if not ffmpeg:
        return None
    ffmpeg_p = Path(ffmpeg)
    ffprobe_p = ffmpeg_p.with_name("ffprobe.exe")
    if not ffprobe_p.is_file():
        return None
    try:
        import hashlib
        info = json.loads((ffmpeg_p.parent.parent / "installed.json").read_text(encoding="utf-8"))
        want = info.get("ffprobe_sha256")
        if not want:
            return None
        digest = hashlib.sha256()
        with ffprobe_p.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != want:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return (str(ffmpeg_p), str(ffprobe_p))


def _c_ffmpeg_tools():
    """Return (ffmpeg, ffprobe) from C:\\ffmpeg\\bin on Windows, or None."""
    if os.name != "nt":
        return None
    base = Path("C:/ffmpeg/bin")
    ffmpeg_p = base / "ffmpeg.exe"
    ffprobe_p = base / "ffprobe.exe"
    if ffmpeg_p.is_file() and ffprobe_p.is_file():
        return (str(ffmpeg_p), str(ffprobe_p))
    return None


def tools(ffmpeg=None,ffprobe=None):
    paths=[ffmpeg or shutil.which("ffmpeg"),ffprobe or shutil.which("ffprobe")]
    if not all(paths):
        # A half pair is unusable: fall back to a complete verified pair.
        # Order: explicit args / PATH first, then the GPU cache, then
        # C:\ffmpeg\bin on Windows. Never auto-downloads.
        pair = _gpu_cache_tools() or _c_ffmpeg_tools()
        if pair:
            paths = list(pair)
    if not all(paths):
        raise MediaError("既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）")
    return tuple(str(local_file(Path(p).resolve(strict=True))) for p in paths)


def ffmpeg_progress_fraction(values,total_seconds):
    """Fraction encoded from one FFmpeg ``-progress`` block.

    ``values`` is the key/value dict FFmpeg prints (``frame``,
    ``out_time_us``, ``out_time`` and friends). Returns None when the
    block carries no usable position, otherwise a fraction clamped to
    0..1. ``out_time_ms`` is accepted as a fallback; despite its name
    FFmpeg reports it in microseconds, like ``out_time_us``.
    """
    try:
        total=float(total_seconds)
    except (TypeError,ValueError):
        return None
    if not np.isfinite(total) or total<=0:
        return None
    seconds=None
    for key in ("out_time_us","out_time_ms"):
        raw=values.get(key)
        if raw not in (None,"","N/A"):
            try:
                seconds=float(raw)/1_000_000
                break
            except (TypeError,ValueError):
                pass
    if seconds is None:
        raw=str(values.get("out_time") or "")
        match=re.fullmatch(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)",raw)
        if match:
            seconds=(int(match.group(1))*3600+int(match.group(2))*60
                     +float(match.group(3)))
    if seconds is None:
        try:
            seconds=float(values.get("frame"))/FPS
        except (TypeError,ValueError):
            return None
    if not np.isfinite(seconds):
        return None
    return max(0.,min(1.,seconds/total))


def encode_progress_message(percent,label):
    """One-line production progress message carrying a percentage.

    The existing progress callback is string-based everywhere (GUI
    queue, logs, tests), so the percentage travels inside the string
    with a fixed prefix the GUI can parse for its progress bar. The
    value is floored and capped at 99: 100% is shown by the GUI only
    when the finished result actually arrives.
    """
    try:
        value=float(percent)
    except (TypeError,ValueError):
        value=0.
    if not np.isfinite(value):
        value=0.
    return f"制作進捗 {max(0,min(99,int(value)))}%｜{label}"


def call(args,timeout=900,stdout=subprocess.PIPE,progress_fraction=None,
         total_seconds=None):
    """Run FFmpeg/ffprobe, optionally reporting encode progress.

    Without ``progress_fraction`` this is exactly the previous
    blocking call. With it, FFmpeg is asked for ``-progress pipe:1``
    and the callback receives a monotonically increasing fraction
    (0..1) of ``total_seconds`` encoded, ending at 1.0 only after the
    process exits successfully. The encode output must be a file:
    stdout carries the progress stream. Callback errors never fail
    the encode itself.
    """
    if isinstance(args,(str,bytes)) or not args:
        raise MediaError("メディア処理のコマンドが空です")
    argv=[str(a) for a in args]
    if not argv[0].strip() or any("\x00" in a for a in argv):
        raise MediaError("メディア処理のコマンドが不正です")
    _finite_number(timeout,"メディア処理の時間上限")
    if timeout<=0:raise MediaError("メディア処理の時間上限が不正です")
    if progress_fraction is None:
        try:
            p=subprocess.run(argv,stdout=stdout,stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL,timeout=timeout,check=False)
        except subprocess.TimeoutExpired as e:
            raise MediaError("メディア処理の時間上限に達しました") from e
        if p.returncode:
            error=p.stderr.decode("utf-8","replace")[-2000:]
            raise MediaError(f"FFmpeg/ffprobe終了コード {p.returncode}: {error}")
        return p
    if stdout is not subprocess.PIPE:
        raise ValueError("progress reporting requires stdout=PIPE")
    if not argv or argv[-1]=="-":
        raise ValueError("progress reporting requires a file output")
    try:
        total=float(total_seconds)
    except (TypeError,ValueError):
        raise ValueError("progress reporting requires total_seconds") from None
    if not np.isfinite(total) or total<=0:
        raise ValueError("progress reporting requires total_seconds")
    if "-progress" not in argv:
        argv[1:1]=["-progress","pipe:1","-nostats"]
    last=[-1.0]
    def emit(fraction):
        if fraction is None:
            return
        fraction=max(0.,min(1.,float(fraction)))
        # Keep the stream monotonic and quiet: retries at a higher
        # layer may restart a segment, and the GUI must not see the
        # bar run backwards or receive hundreds of tiny updates.
        if fraction<last[0] or fraction-last[0]<.001 and fraction<1:
            return
        last[0]=fraction
        try:
            progress_fraction(fraction)
        except Exception:
            pass
    emit(0.)
    proc=subprocess.Popen(argv,stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE,stdin=subprocess.DEVNULL)
    stderr_chunks=[]
    def read_progress():
        values={}
        try:
            for raw in proc.stdout:
                line=raw.decode("utf-8","replace").strip()
                if "=" not in line:
                    continue
                key,value=line.split("=",1)
                values[key.strip()]=value.strip()
                if key.strip()=="progress":
                    emit(ffmpeg_progress_fraction(values,total))
                    values={}
        except (OSError,ValueError):
            pass
    def read_stderr():
        try:
            while True:
                chunk=proc.stderr.read(65536)
                if not chunk:
                    break
                stderr_chunks.append(chunk)
        except (OSError,ValueError):
            pass
    readers=[threading.Thread(target=read_progress,daemon=True),
             threading.Thread(target=read_stderr,daemon=True)]
    for reader in readers:
        reader.start()
    try:
        returncode=proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        proc.kill()
        proc.wait()
        for reader in readers:
            reader.join(timeout=5)
        for stream in (proc.stdout,proc.stderr):
            if stream is not None:
                stream.close()
        raise MediaError("メディア処理の時間上限に達しました") from e
    for reader in readers:
        reader.join(timeout=5)
    for stream in (proc.stdout,proc.stderr):
        if stream is not None:
            stream.close()
    stderr=b"".join(stderr_chunks)
    if returncode:
        error=stderr.decode("utf-8","replace")[-2000:]
        raise MediaError(f"FFmpeg/ffprobe終了コード {returncode}: {error}")
    emit(1.)
    return subprocess.CompletedProcess(argv,returncode,b"",stderr)


_NVENC_PROBE_CACHE={}

# fix35-A: NVENC profile ladder.  On the user's GTX 1070 Ti
# (Pascal) the single old probe profile (-preset p5 -tune hq
# -rc vbr -cq 18 -b:v 0) fails with "Invalid argument", so the
# whole production silently fell back to libx264 even though the
# GPU can encode.  The ladder tries argument sets from the
# modern/high-quality end down to a minimal one, actually
# encoding with each, and adopts the first that succeeds:
#   (a) the previous production profile (newer GPUs / drivers);
#   (b) one preset step down, no -tune, B-frames off explicitly;
#   (c) the pre-p1..p7 naming Pascal-era form (-preset medium
#       with -rc vbr_hq), which old drivers/FFmpeg builds accept
#       where p-presets / -tune are rejected;
#   (d) constant-QP, the oldest rate-control mode;
#   (e) minimal fixed bitrate -- almost any NVENC accepts this.
# Order matters: quality first, compatibility last.  Each entry
# is (profile name for QA/logs, codec-head args after -c:v).
NVENC_PROFILES=(
    ("p5_hq_vbr_cq18",
     ("-preset","p5","-tune","hq","-rc","vbr","-cq","18","-b:v","0")),
    ("p4_vbr_cq19_bf0",
     ("-preset","p4","-rc","vbr","-cq","19","-b:v","0","-bf","0")),
    ("medium_vbr_hq_cq19",
     ("-preset","medium","-rc","vbr_hq","-cq","19","-b:v","0")),
    ("medium_constqp_qp18",
     ("-preset","medium","-rc","constqp","-qp","18")),
    ("minimal_b12m",
     ("-b:v","12M")),
)

# Video tail shared by every adopted profile in production (the
# same tail ENCODE_NVENC always had, so segment GOP / timescale
# stay identical whichever profile wins; callers append their own
# audio args).  The probe encodes with this tail too, so a tail
# option the GPU/driver rejects is caught by the ladder, not by
# the first real segment.
_NVENC_VIDEO_TAIL=("-threads","4","-pix_fmt","yuv420p","-g","60",
                   "-keyint_min","60","-sc_threshold","0","-bf","0",
                   "-video_track_timescale","60000")


def _nvenc_args_for(profile):
    """Full production video args for one NVENC_PROFILES entry."""
    _name,head=profile
    return ["-c:v","h264_nvenc",*head,*_NVENC_VIDEO_TAIL]


def probe_nvenc(ffmpeg):
    """Actually try short NVENC encodes down the profile ladder.

    An encoder list entry is NOT proof: this VM's FFmpeg lists
    h264_nvenc but has no NVIDIA GPU, so a list check alone (the
    Trial app's gpu_encoder_available) would lie.  Each candidate
    in NVENC_PROFILES is really encoded (30 frames of testsrc2 at
    the production size/rate, 1920x1080/60 -- the old 1280x720
    probe could pass a profile the production size rejects) and
    the first that succeeds is adopted and cached per ffmpeg path
    for the process lifetime, so a production probes at most once.

    Returns (ok, reason): ok is True when some profile encoded;
    reason is "" then, and on failure a Japanese summary carrying
    how many candidates were tried and the last error, so the
    libx264 fallback is explainable in QA/logs.  The adopted
    profile is available via nvenc_encode_args() /
    nvenc_profile_name().
    """
    path=str(ffmpeg)
    if path not in _NVENC_PROBE_CACHE:
        _NVENC_PROBE_CACHE[path]=_probe_nvenc_once(path)
    result=_NVENC_PROBE_CACHE[path]
    return result["ok"],result["reason"]


def _probe_nvenc_once(ffmpeg):
    """One ladder run; returns the cache dict (see probe_nvenc)."""
    def fail(reason,tried=0):
        return {"ok":False,"reason":reason,"profile":None,"tried":tried}
    try:
        p=subprocess.run([str(ffmpeg),"-hide_banner","-encoders"],
                         stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL,timeout=30,check=False)
    except (OSError,subprocess.TimeoutExpired):
        return fail("NVENC のエンコーダ一覧を確認できませんでした"
                    "（試した候補0件）")
    if b"h264_nvenc" not in (p.stdout or b""):
        return fail("h264_nvenc が FFmpeg のエンコーダ一覧にありません"
                    "（試した候補0件）")
    # Actually encode with each candidate in ladder order.  The
    # null muxer discards the output; only the encoder accepting
    # the render matters.  A missing driver/GPU, or a profile the
    # GPU generation rejects (Pascal vs p5/-tune), fails here even
    # though the encoder is listed -- then the next candidate is
    # tried instead of giving up on NVENC entirely.
    last_detail=""
    for index,profile in enumerate(NVENC_PROFILES):
        try:
            p=subprocess.run(
                [str(ffmpeg),"-hide_banner","-v","error","-nostdin",
                 "-f","lavfi",
                 "-i","testsrc2=size=1920x1080:rate=60:duration=0.5",
                 *_nvenc_args_for(profile),"-f","null","-"],
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,timeout=30,check=False)
        except subprocess.TimeoutExpired:
            last_detail="テストエンコードが時間上限に達しました"
            continue
        except OSError as exc:
            last_detail=f"テストエンコードを実行できませんでした（{exc}）"
            continue
        if p.returncode==0:
            return {"ok":True,"reason":"","profile":profile,
                    "tried":index+1}
        lines=(p.stderr or b"").decode("utf-8","replace").strip().splitlines()
        last_detail="; ".join(lines[-2:])[:300] if lines else \
            f"終了コード {p.returncode}"
    return fail("NVENC のテストエンコードに全て失敗しました"
                f"（試した候補{len(NVENC_PROFILES)}件、"
                f"最後のエラー: {last_detail}）",
                tried=len(NVENC_PROFILES))


def _adopted_nvenc_profile(ffmpeg):
    """Adopted (name, head) profile, probing first if needed.

    None when no profile could be adopted.  When probe_nvenc
    reports success but the cache holds no profile -- only
    possible when probe_nvenc itself was replaced (tests mocking
    a GPU) -- the first ladder profile is the adopted one, which
    is exactly the old fixed ENCODE_NVENC head."""
    path=str(ffmpeg)
    ok,_reason=probe_nvenc(path)
    if not ok:
        return None
    cached=_NVENC_PROBE_CACHE.get(path) or {}
    return cached.get("profile") or NVENC_PROFILES[0]


def nvenc_encode_args(ffmpeg):
    """Production video encode args for the adopted NVENC profile.

    Probes (the ladder) first when that has not happened yet.
    Returns a fresh list ``["-c:v","h264_nvenc", *profile head,
    *shared video tail]``; callers append their audio args.
    Returns None when no profile could be adopted -- the caller
    then falls back to libx264 and can quote probe_nvenc's reason.
    """
    profile=_adopted_nvenc_profile(ffmpeg)
    if profile is None:
        return None
    return _nvenc_args_for(profile)


def nvenc_profile_name(ffmpeg):
    """Adopted NVENC profile name for QA/logs, or None.

    Probes first when needed, like nvenc_encode_args."""
    profile=_adopted_nvenc_profile(ffmpeg)
    return profile[0] if profile else None


def cached_nvenc_profile_name(ffmpeg):
    """Adopted profile name WITHOUT probing, or None.

    For callers that must follow an adoption decision made
    upstream (assemble: the encoder policy lives in production,
    and a "cpu" policy must not be overridden by a fresh probe
    there).  None when nothing was probed/adopted yet."""
    cached=_NVENC_PROBE_CACHE.get(str(ffmpeg)) or {}
    profile=cached.get("profile")
    return profile[0] if cached.get("ok") and profile else None


def probe(path, ffprobe, count=False):
    if path is None or (isinstance(path,str) and not path.strip()):
        raise MediaError("調べるファイルのパスが空です")
    if not ffprobe or (isinstance(ffprobe,str) and not ffprobe.strip()):
        raise MediaError("ffprobe が指定されていません")
    cmd=[ffprobe,"-v","error","-protocol_whitelist","file,pipe","-show_streams","-show_format","-of","json"]
    if count:cmd+=["-count_frames"]
    p=call(cmd+[str(path)],timeout=1200 if count else 60)
    return json.loads(p.stdout)


def stream(data,kind):
    if not isinstance(data,dict) or kind not in ("video","audio"):
        raise MediaError("素材のストリーム情報が不正です")
    rows=[s for s in data.get("streams",[]) if isinstance(s,dict) and s.get("codec_type")==kind and not (s.get("disposition") or {}).get("attached_pic")]
    if not rows:raise MediaError(f"{kind} stream missing")
    return rows[0]


def duration(data,kind=None):
    if not isinstance(data,dict):
        raise MediaError("素材の長さを特定できません")
    item=stream(data,kind) if kind else data.get("format")
    if not isinstance(item,dict):
        raise MediaError("素材の長さを特定できません")
    try:d=float(item.get("duration") or data["format"]["duration"])
    except (ValueError,TypeError,KeyError) as e:raise MediaError("素材の長さを特定できません") from e
    if not np.isfinite(d) or d<=0:raise MediaError("invalid duration")
    return d


def decode_pcm(path, ffmpeg, seconds, start=0.):
    """Raw PCM decode only (11025Hz mono float32), no beat analysis.

    Same FFmpeg call as decode_music(), but analyze_pcm() is not
    called: section auto-selection needs the whole file's energy
    curve, and a low beat confidence must not block it (a song with
    unreadable beats still has a readable energy curve). Range
    0.5-900 seconds (at least one energy bin). Decode failure and
    out-of-range requests raise MediaError.
    """
    seconds=_finite_number(seconds,"PCMデコード秒数")
    start=_finite_number(start,"PCMデコード開始位置")
    if not 0.5 <= seconds <= 900 or start < 0:
        raise MediaError("PCMデコード範囲は0.5〜900秒です")
    p = call([ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-ss", f"{start:.9f}", "-protocol_whitelist", "file,pipe", "-i", path,
              "-t", f"{seconds:.9f}", "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "11025",
              "-f", "f32le", "-"], timeout=180)
    return np.frombuffer(p.stdout, dtype="<f4")


def decode_music(path,ffmpeg,seconds,start=0.):
    seconds=_finite_number(seconds,"楽曲分析秒数")
    start=_finite_number(start,"楽曲分析開始位置")
    if not 4<=seconds<=900 or start<0:raise MediaError("楽曲分析範囲は4〜900秒です")
    p=call([ffmpeg,"-hide_banner","-v","error","-nostdin","-ss",f"{start:.9f}","-protocol_whitelist","file,pipe","-i",path,
            "-t",f"{seconds:.9f}","-map","0:a:0","-vn","-ac","1","-ar","11025",
            "-f","f32le","-"],timeout=180)
    pcm=np.frombuffer(p.stdout,dtype="<f4")
    return analyze_pcm(pcm)


def _sec(n):return f"{n/FPS:.9f}"


def _validate_plan(plan,source_frames,music_frames,multi_source=False):
    if not isinstance(plan,dict) or plan.get("schema")!="AC_MONTAGE_PLAN_V1" or plan.get("fps")!=FPS:
        raise MediaError("unsupported plan")
    for label,value in (("映像フレーム数",source_frames),("楽曲フレーム数",music_frames)):
        if type(value) is not int or value<0:
            raise MediaError(f"{label}が不正です")
    if music_frames<=0:
        raise MediaError("楽曲フレーム数が不正です")
    shots=plan.get("shots")
    if not isinstance(shots,list) or not 1<=len(shots)<=200:
        raise MediaError("invalid shot count")
    beat_frames=plan.get("beat_frames")
    if not isinstance(beat_frames,list) or not beat_frames \
            or any(type(b) is not int or b<0 for b in beat_frames):
        raise MediaError("計画のビート情報が不正です")
    if type(plan.get("duration_frames")) is not int or plan["duration_frames"]<=0:
        raise MediaError("計画の長さが不正です")
    cursor=0; src_end=0; beats=set(beat_frames)
    for shot in shots:
        if not isinstance(shot,dict):
            raise MediaError("計画のショット形式が不正です")
        try:
            a,b,c,d,impact=[shot[k] for k in ("source_start","source_end","output_start","output_end","anchor_output")]
        except KeyError as exc:
            raise MediaError("計画のショット形式が不正です") from exc
        # Multi-source (dor clips): source ranges are file-local, so
        # monotonicity across shots does not apply; each shot's range
        # is checked against its own file by the caller.
        src_ok=(0<=a<b) if multi_source else (0<=src_end<=a<b<=source_frames)
        if any(type(x) is not int for x in (a,b,c,d,impact)) or not (src_ok and c==cursor and d>c and b-a==d-c and c<=impact<d and impact in beats):
            raise MediaError("plan interval/beat invariant failed")
        evs=shot.get("events")
        if not isinstance(evs,(list,tuple)) or not evs or any(
                not isinstance(e,dict) or type(e.get("source_frame")) is not int
                or type(e.get("output_frame")) is not int for e in evs):
            raise MediaError("計画のイベント形式が不正です")
        if not any(e.get("id")==shot.get("anchor_event") and e["output_frame"]==impact for e in evs):
            raise MediaError("anchor mismatch")
        if any(not(a<=e["source_frame"]<b and e["output_frame"]==c+e["source_frame"]-a) for e in evs):
            raise MediaError("event timing mismatch")
        g=shot.get("grade")
        if isinstance(g,bool) or not isinstance(g,(int,float)) or not np.isfinite(g) or not 0<=g<=1:raise MediaError("invalid grade")
        cursor=d;src_end=b
    if cursor!=plan["duration_frames"] or cursor>music_frames:raise MediaError("invalid duration")
    return shots


def _render_shot(source,shot,dst,ffmpeg,progress_fraction=None):
    if not isinstance(shot,dict) or type(shot.get("source_start")) is not int \
            or type(shot.get("source_end")) is not int:
        raise MediaError("ショットの区間が不正です")
    n=shot["source_end"]-shot["source_start"]; d=_sec(n)
    if n<1 or shot["source_start"]<0:
        raise MediaError("ショットの区間が不正です")
    _finite_number(shot.get("grade"),"ショットの色調整")
    dst=prepare_candidate(dst)
    grade=shot["grade"]; contrast=1+grade*.12; sat=1+grade*.08
    # fix33: pin SAR/format before pad (see production_render).
    vf=("fps=60,scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "setsar=1,format=yuv420p,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,"
        f"eq=contrast={contrast:.5f}:saturation={sat:.5f},format=yuv420p,"
        f"trim=end_frame={n},setpts=PTS-STARTPTS")
    af=f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad,atrim=duration={d},asetpts=PTS-STARTPTS"
    # One shot per process, normalized H264 + lossless PCM, bounded threads.
    call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-ss",_sec(shot["source_start"]),
        "-protocol_whitelist","file,pipe","-i",source,"-t",d,"-map","0:v:0","-map","0:a:0","-vf",vf,"-af",af,
        "-filter_threads","2","-threads","4","-c:v","libx264","-preset","fast","-crf","17",
        "-pix_fmt","yuv420p","-video_track_timescale","60000","-c:a","pcm_s16le","-ar","48000",
        "-ac","2",dst],timeout=1200,progress_fraction=progress_fraction,
        total_seconds=float(d) if progress_fraction is not None else None)
    verify_candidate(dst)


def verify_output(path,expected_frames,ffmpeg,ffprobe,aspect="16:9"):
    """Final MP4 objective QA. `aspect` is the expected shape:
    "16:9" expects 1920x1080, "9:16" expects 1080x1920 (Shorts,
    design section 4.4). Codec (h264), 60fps and AAC checks are
    shared. An unknown aspect fails loudly. The resolution check key
    is "resolution" (the old "1080p" key would be wrong for vertical)."""
    if type(expected_frames) is not int or expected_frames<=0:
        raise MediaError("検証する出力のフレーム数が不正です")
    verify_candidate(path)
    p=probe(path,ffprobe,count=True)
    v,a=stream(p,"video"),stream(p,"audio")
    try:
        frames=int(v["nb_read_frames"]); fps=float(Fraction(v["avg_frame_rate"]))
        vd=duration(p,"video");ad=duration(p,"audio")
    except (ValueError,KeyError,ZeroDivisionError) as e:raise MediaError("output timing probe failed") from e
    if aspect=="9:16":
        ew,eh=1080,1920
    elif aspect=="16:9":
        ew,eh=1920,1080
    else:
        raise MediaError("縦横の指定が不正です（16:9 / 9:16）")
    exp=expected_frames/FPS
    checks={"h264":v.get("codec_name")=="h264", "resolution":v.get("width")==ew and v.get("height")==eh,
        "60fps":abs(fps-60)<.03,"frame_count":frames==expected_frames,
        "duration":abs(vd-exp)<=.05,"av_duration":abs(ad-vd)<=.08,
        "aac_stereo":a.get("codec_name")=="aac" and a.get("channels")==2 and a.get("sample_rate")=="48000"}
    # Decode both tracks with -xerror, and measure audio peak/mean.
    q=call([ffmpeg,"-hide_banner","-v","info","-xerror","-nostdin","-protocol_whitelist","file,pipe","-i",path,"-map","0:v:0","-map","0:a:0","-af","volumedetect","-f","null","-"],timeout=1200)
    log=q.stderr.decode("utf-8","replace")
    peak=re.findall(r"max_volume:\s*(-?(?:\d+(?:\.\d+)?|inf)) dB",log)
    mean=re.findall(r"mean_volume:\s*(-?(?:\d+(?:\.\d+)?|inf)) dB",log)
    peak_db=float(peak[-1]) if peak else None;mean_db=float(mean[-1]) if mean else None
    checks["audio_non_silent"]=mean_db is not None and mean_db>-55
    checks["audio_headroom"]=peak_db is not None and peak_db<=-.1
    if not all(checks.values()):raise MediaError("output QA HOLD: "+json.dumps(checks))
    return {"status":"PASS_OBJECTIVE_MEDIA_QA","checks":checks,"frames":frames,
            "fps":fps,"video_seconds":vd,"audio_seconds":ad,"audio_peak_db":peak_db,
            "audio_mean_db":mean_db,"aspect":aspect,"visual_quality":"NOT_RUN_REAL_LOL","game_audio_isolation":"NOT_RUN"}

def render(source,music,output,plan,ffmpeg,ffprobe,*,music_start=0.,progress=lambda x:None):
    source=local_file(source);music=local_file(music)
    if str(output).startswith(("//","\\\\")) or "://" in str(output):raise MediaError("local output required")
    out=Path(output).expanduser()
    if out.suffix.lower()!=".mp4" or out.exists() or out.is_symlink():
        raise MediaError("新規 .mp4 出力先を指定（上書き禁止）")
    if not out.parent.is_dir():raise MediaError("output parent missing")
    out=out.parent.resolve()/out.name
    src=probe(source,ffprobe);mu=probe(music,ffprobe)
    source_video=stream(src,"video");stream(src,"audio");stream(mu,"audio")
    music_start=_finite_number(music_start,"楽曲の開始位置")
    if music_start<0:
        raise MediaError("invalid music start")
    shots=_validate_plan(plan,int(duration(src,"video")*FPS+1e-6),int((duration(mu,"audio")-music_start)*FPS+1e-6))
    d=_sec(plan["duration_frames"])
    with tempfile.TemporaryDirectory(prefix=".autocine-montage-",dir=out.parent) as tmp:
        root=Path(tmp); entries=[]
        total_frames=sum(shot["output_end"]-shot["output_start"] for shot in shots)
        done_frames=0
        last_percent=[-1]
        def emit(percent,label):
            message=encode_progress_message(percent,label)
            value=int(message.split("%",1)[0].rsplit(" ",1)[1])
            if value!=last_percent[0]:
                last_percent[0]=value
                progress(message)
        for i,shot in enumerate(shots):
            name=f"shot-{i:04d}.mov"
            frames=shot["output_end"]-shot["output_start"]
            label=f"編集中 {i+1}/{len(shots)}"
            emit(85*done_frames/total_frames,label)
            _render_shot(source,shot,root/name,ffmpeg,
                progress_fraction=lambda f,base=done_frames,n=frames,label=label:
                    emit(85*(base+n*f)/total_frames,label))
            done_frames+=frames
            emit(85*done_frames/total_frames,label)
            entries.append(f"file '{name}'\nduration {_sec(shot['output_end']-shot['output_start'])}\n")
        lst=prepare_candidate(root/"segments.ffconcat");lst.write_text("ffconcat version 1.0\n"+"".join(entries),encoding="ascii")
        candidate=prepare_candidate(root/"candidate.mp4")
        # Continuous music track: never cut/restart BGM between clips.
        ag=("[0:a]aresample=48000,aformat=channel_layouts=stereo,volume=0.64[g];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim=duration={d},asetpts=PTS-STARTPTS,volume=0.32[m];"
            "[g][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.94:latency=1[a]")
        emit(85,"楽曲・ゲーム音を合成中")
        call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-f","concat","-safe","1","-protocol_whitelist","file,pipe","-i",lst,
              "-ss",f"{music_start:.9f}","-protocol_whitelist","file,pipe","-i",music,"-filter_complex",ag,"-map","0:v:0","-map","[a]",
              "-t",d,"-c:v","copy","-c:a","aac","-b:a","320k","-ar","48000","-ac","2",
              "-movflags","+faststart",candidate],timeout=1200,
             progress_fraction=lambda f:emit(85+10*f,"楽曲・ゲーム音を合成中"),
             total_seconds=float(d))
        verify_candidate(candidate,expected_seconds=float(d),ffprobe=ffprobe)
        emit(96,"出力品質を検証中")
        qa=verify_output(candidate,plan["duration_frames"],ffmpeg,ffprobe)
        try:source_fps=float(Fraction(source_video["avg_frame_rate"]))
        except (KeyError,ValueError,ZeroDivisionError):source_fps=None
        qa["source_video"]={"width":source_video.get("width"),"height":source_video.get("height"),
                            "avg_fps":source_fps,"scaled_or_padded":(source_video.get("width"),source_video.get("height"))!=(1920,1080),
                            "fps_normalized":source_fps is None or abs(source_fps-60)>.03}
        qa["music_and_game_mix"]="source_audio_plus_continuous_music"
        # Same-directory file link is create-only, even if a competing file appears.
        try:os.link(candidate,out)
        except OSError as e:raise MediaError("新規出力の安全な確定に失敗しました（既存ファイルは未変更）") from e
    return qa
