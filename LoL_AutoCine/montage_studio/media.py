"""Local FFmpeg render and objective QA. No changes to existing AutoCine recorder."""
from __future__ import annotations

import copy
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
from .music import analyze_pcm, music_gain_expr


class MediaError(RuntimeError):
    pass


def _finite_number(value, label):
    """Boundary check: a real finite number (bool/nan/inf/'' rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not np.isfinite(value):
        raise MediaError(f"{label}が不正です（有限の数値が必要です）")
    return float(value)


# fix48 game audio: was 0.64 (louder than music 0.32; pings/UI
# included), then 0.25 around kills / 0.12 elsewhere.
# fix66 put kill windows at 0.16 (-6.0dB under the music base)
# and elsewhere 0.12 (-8.5dB) so game peaks could not mask
# the BGM.  fix77 (Aimin 2026-12-15: ゲーム音もクリップに
# 入れる): on the real dor.gg recording extract that policy
# made the game sound inaudible under the music -- the mix
# measured -14 LUFS with no audible game track.  Game audio
# is now a foreground element around kills: base 0.24
# (-2.5dB under the 0.32 music base, skills/AA audible
# throughout) rising to 0.48 (+3.5dB over the music base,
# which also ducks -3dB at the kill) across a +-1.6s window
# so the approach, the kill and the aftermath all carry
# game sound.  Ramps are 0.5s smoothstep at both edges (no
# one-frame gain step, the fix66 gate lesson).
GAME_AUDIO_KILL_VOLUME = 0.48
GAME_AUDIO_BASE_VOLUME = 0.24
GAME_AUDIO_GATE_SECONDS = 1.6
GAME_AUDIO_RAMP_SECONDS = 0.5
# Game-branch peak control: a downward compressor with no
# makeup gain tames kill/UI peaks before they can drive the
# final limiter; threshold sits above the base level so
# ordinary play passes untouched and only loud kill peaks
# (gated up to 0.48) are pulled down.  The limiter ceiling
# sits just above the loudest possible gated sample (0.48),
# so it only catches float overshoot, never rides the level.
# level=0 matters: alimiter's auto level (the default) quietly
# re-gains the whole track (measured +0.5dB on a synthetic mix
# whose peaks never reached the limit).
GAME_AUDIO_COMPRESSOR = ("acompressor=threshold=0.20:ratio=3:"
                         "attack=3:release=150:makeup=1")
GAME_AUDIO_LIMITER = "alimiter=limit=0.52:level=0:latency=1"
# Final mix ceiling: -1dBFS true-peak target of the loudnorm
# stage, enforced by a plain limiter (no auto level).
FINAL_LIMITER = "alimiter=limit=0.89:level=0:latency=1"


def _smoothstep_expr(argument):
    return f"pow({argument},2)*(3-2*({argument}))"


def game_audio_volume_expr(shots):
    """FFmpeg volume expression for game audio (eval=frame).

    Kill windows come from shot events' output_frame (60fps):
    a plateau at GAME_AUDIO_KILL_VOLUME around each kill with
    smoothstep ramps at both edges (no one-frame gain step).
    Overlapping windows cap at the kill level via min(1, ...).
    No events -> constant base volume.
    """
    windows = []
    seen = set()
    for shot in shots or ():
        if not isinstance(shot, dict):
            continue
        for ev in shot.get("events") or ():
            if not isinstance(ev, dict):
                continue
            frame = ev.get("output_frame")
            if isinstance(frame, int) and not isinstance(frame, bool) \
                    and frame >= 0 and frame not in seen:
                seen.add(frame)
                t = frame / FPS
                ramp = GAME_AUDIO_RAMP_SECONDS
                up = _smoothstep_expr(
                    f"clip((t-{max(0.0, t - GAME_AUDIO_GATE_SECONDS):.3f})"
                    f"/{ramp:.3f},0,1)")
                down = _smoothstep_expr(
                    f"clip(({t + GAME_AUDIO_GATE_SECONDS:.3f}-t)"
                    f"/{ramp:.3f},0,1)")
                windows.append(f"({up})*({down})")
    if not windows:
        return f"{GAME_AUDIO_BASE_VOLUME:.2f}"
    gate = "+".join(windows)
    lift = GAME_AUDIO_KILL_VOLUME - GAME_AUDIO_BASE_VOLUME
    return (f"{GAME_AUDIO_BASE_VOLUME:.2f}"
            f"+{lift:.2f}*min(1,{gate})")


def game_audio_filter(shots):
    """Game-audio branch filter: gated gain, compressor, limiter.

    The single chain every mix path should apply to the joined
    game audio (production_render still applies only the volume
    expression -- see the fix66 wiring note in the report).
    """
    return (f"volume='{game_audio_volume_expr(shots)}':eval=frame,"
            f"{GAME_AUDIO_COMPRESSOR},{GAME_AUDIO_LIMITER}")


def loudness_filter():
    """-14 LUFS loudnorm + final limiter (fix66).

    Single-pass loudnorm to the -14 LUFS / -1dBTP target (the
    existing fix38 stage, kept: measured on a synthetic mix it
    did not pump the quiet sections), back to 48kHz, then a
    plain limiter at the same -1dB ceiling with auto level
    OFF.  correct_loudness() afterwards linear-corrects the
    integrated value the dynamic pass lands on (~1.3dB hot).
    """
    return (f"loudnorm=I={AUDIO_TARGET_LUFS:.0f}:TP=-1.0:LRA=11,"
            f"aresample=48000,{FINAL_LIMITER}")


def _audio_label(label):
    if not isinstance(label, str) \
            or not re.fullmatch(r"[A-Za-z0-9_:.\-]+", label or ""):
        raise MediaError(f"音声ラベルが不正です：{label!r}")
    return label


def audio_mix_parts(game_label, music_label, duration_seconds,
                    shots=None, music_envelope=None,
                    duck_events=None, fade_filter=""):
    """Filter parts mixing joined game audio + continuous music.

    Output label [a].  The music is ONE continuous input: never
    cut, restarted, faded or lowpassed at shot boundaries; its
    gain comes from music.music_gain_expr (envelope clamped to
    +-1dB with gliding boundaries, ducking floored at -3dB).
    Game audio goes through game_audio_filter (fix77: base
    -2.5dB under the music base, +3.5dB over it across the
    +-1.6s kill window, compressed, limited).  The sum is loudnormed
    to -14 LUFS and limited; `fade_filter` is the caller's
    finale afade fragment (leading comma) applied last, or "".
    """
    game_label = _audio_label(game_label)
    music_label = _audio_label(music_label)
    duration = _finite_number(duration_seconds, "ミックスの長さ")
    if duration <= 0:
        raise MediaError("ミックスの長さが不正です")
    if fade_filter and (not fade_filter.startswith(",")
                        or any(c in fade_filter for c in ";[]")):
        raise MediaError("フェードフィルタが不正です")
    d = f"{duration:.9f}"
    return [
        f"[{game_label}]aresample=48000,"
        f"aformat=channel_layouts=stereo,{game_audio_filter(shots)}[g]",
        f"[{music_label}]aresample=48000,"
        f"aformat=channel_layouts=stereo,atrim=duration={d},"
        f"asetpts=PTS-STARTPTS,"
        f"volume='{music_gain_expr(music_envelope, duck_events)}'"
        f":eval=frame[m]",
        "[g][m]amix=inputs=2:duration=first"
        ":dropout_transition=0:normalize=0,"
        f"{loudness_filter()}{fade_filter}[a]",
    ]


def audio_boundary_join_parts(labels):
    """(parts, final_label) joining segment game audio in order.

    fix66 root cause of the 0.12-0.15s audio dropouts: the
    xfade/smart-cut assemble padded the outgoing game audio
    with SILENCE (apad whole_dur=cumulative+transition) and
    acrossfaded that silence against the incoming segment, so
    at every shot boundary the game audio faded in from zero
    over the full 0.12-0.30s transition (measured -14dB in the
    first 50ms after a 0.15s boundary on synthetic tones).
    The video dissolve may keep its freeze-padded tail; the
    audio must not.  A plain concat switches at the boundary
    instant: no silence gap, no fade, no timing drift (an
    acrossfade of real audio would shorten the track and pull
    every later kill out of sync).  The possible click is
    masked by the continuous music and the game track's
    foreground level.  One label joins to itself with no parts.
    """
    labels = [_audio_label(label) for label in labels or ()]
    if not labels:
        raise MediaError("結合する音声がありません")
    parts = []
    current = labels[0]
    for i, label in enumerate(labels[1:], start=1):
        out = f"xa{i}"
        parts.append(f"[{current}][{label}]concat=n=2:v=0:a=1[{out}]")
        current = out
    return parts, current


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
        # fix45: name the missing file -- a bare message made the
        # music-only reuse failure undiagnosable from the log.
        raise MediaError(
            "素材は既存のローカル通常ファイルを指定してください"
            f"（見つかりません: {p}）")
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


# fix36-D: FFmpeg candidate selection.  The research
# (research/gpu-effects-apps.md) found the likely cause of NVENC
# failing on the PC: PATH points at a new FFmpeg 9.1 build whose
# nv-codec-headers demand driver 610, which Pascal (GTX 1070 Ti,
# 580-series ceiling) can never install, while the bundled GPU
# cache holds BtbN 8.1.4 (driver floor 570) that would work.
# PATH-first lookup therefore picked the one build that cannot
# encode.  tools() now enumerates every candidate pair -- GPU
# cache first, then PATH, then C:\ffmpeg\bin -- and, when there
# is an actual choice to make, NVENC-probes them in that order
# and adopts the first pair that really encodes.  Probing stops
# at the first success and every probe is cached per ffmpeg path
# (probe_nvenc), so production pays for it at most once per
# candidate per process.  With a single candidate there is no
# choice, so tools() does not probe at all: the encoder policy
# resolution downstream probes exactly when NVENC is wanted,
# which keeps CPU-policy / preview / ffprobe-only callers from
# paying for a probe they do not need.  Callers that know NVENC
# is unwanted can also pass prefer_nvenc=False.  When every
# candidate fails NVENC the first candidate (GPU cache) is still
# returned -- never an error -- so libx264 production proceeds
# exactly as before, with the combined failure reason recorded
# on that candidate's probe result for QA.  Never auto-downloads.
_LAST_TOOL_SELECTION={}


def _validated_pair(pair):
    """(ffmpeg, ffprobe) resolved + local-file checked, or raise."""
    return tuple(str(local_file(Path(p).resolve(strict=True)))
                 for p in pair)


def _tool_candidates():
    """Candidate (source, ffmpeg, ffprobe) pairs in priority order.

    GPU cache (BtbN 8.1.4, driver floor 570) first, then PATH,
    then C:\\ffmpeg\\bin.  Only complete, valid pairs are listed
    (a half pair is unusable and never mixed with another
    build's half), and pairs whose ffmpeg resolves to an already
    listed file are dropped -- on the PC PATH and C:\\ffmpeg\\bin
    are usually the same binary, and probing it twice would only
    slow production down."""
    raw=[("GPUキャッシュ（BtbN 8.1.4）",_gpu_cache_tools())]
    path_ffmpeg=shutil.which("ffmpeg")
    path_ffprobe=shutil.which("ffprobe")
    raw.append(("PATH",(path_ffmpeg,path_ffprobe)
                if path_ffmpeg and path_ffprobe else None))
    raw.append((r"C:\ffmpeg\bin",_c_ffmpeg_tools()))
    candidates=[]
    seen=set()
    for source,pair in raw:
        if not pair:
            continue
        try:
            ffmpeg,ffprobe=_validated_pair(pair)
        except (MediaError,OSError):
            continue
        key=ffmpeg.casefold() if os.name=="nt" else ffmpeg
        if key in seen:
            continue
        seen.add(key)
        candidates.append((source,ffmpeg,ffprobe))
    return candidates


def _candidate_info(source,ffmpeg,ffprobe,probed):
    """Selection-detail row for one candidate pair."""
    info={"source":source,"ffmpeg":ffmpeg,"ffprobe":ffprobe,
          "probed":bool(probed),"ok":None,"reason":"",
          "profile_name":None,"ffmpeg_version":"",
          "driver_version":None,"generation_mismatch":None}
    if probed:
        detail=nvenc_probe_detail(ffmpeg) or {}
        info.update(ok=detail.get("ok"),reason=detail.get("reason",""),
                    profile_name=detail.get("profile_name"),
                    ffmpeg_version=detail.get("ffmpeg_version",""),
                    driver_version=detail.get("driver_version"),
                    generation_mismatch=detail.get("generation_mismatch"))
    return info


def _record_tool_selection(infos,chosen_source,note=""):
    _LAST_TOOL_SELECTION.clear()
    _LAST_TOOL_SELECTION.update(
        candidates=[dict(info) for info in infos],
        chosen_source=chosen_source,note=note)


def tool_selection_detail():
    """How the last tools() call chose its pair ({} if none yet).

    Per-candidate source/paths, whether it was NVENC-probed, the
    probe outcome/reason, ffmpeg version, NVIDIA driver version
    and any generation mismatch, plus the chosen source.  For
    QA/logs; reading it never probes."""
    detail=dict(_LAST_TOOL_SELECTION)
    if "candidates" in detail:
        detail["candidates"]=[dict(info)
                              for info in detail["candidates"]]
    return detail


def _note_other_candidate_failures(chosen_ffmpeg,infos):
    """Fold the other candidates' NVENC failures into the chosen
    candidate's cached probe reason, once.

    QA records only the chosen ffmpeg's probe reason
    (encoder_probe_reason), so without this the decisive line --
    e.g. the PATH build demanding driver 610 -- would be lost
    when the GPU-cache pair is the one returned for libx264."""
    others=[info for info in infos
            if info["ffmpeg"]!=chosen_ffmpeg and info["probed"]
            and info["ok"] is False]
    cached=_NVENC_PROBE_CACHE.get(str(chosen_ffmpeg))
    if not others or not cached or cached.get("ok"):
        return
    marker="他のFFmpeg候補もNVENC不可:"
    if marker in cached.get("reason",""):
        return
    notes=[]
    for info in others:
        mismatch=info.get("generation_mismatch") or {}
        if mismatch:
            need=[]
            if mismatch.get("required_api"):
                need.append(f"NVENC API {mismatch['required_api']}")
            if mismatch.get("minimum_driver"):
                need.append(f"ドライバ{mismatch['minimum_driver']}以上")
            notes.append(f"{info['source']}のffmpeg（{info['ffmpeg']}）は"
                         "世代不一致（"+"／".join(need)+"要求）")
        else:
            notes.append(f"{info['source']}のffmpeg（{info['ffmpeg']}）も"
                         "テストエンコード失敗")
    cached["reason"]=(cached.get("reason","")+" "+marker+" "
                      +"、".join(notes)
                      +"。GPU用ffmpegビルド（BtbN 8.1.4等、ドライバ下限"
                      "570以下）を使うか、NVIDIAドライバを570以上"
                      "（Pascalは580系が上限）にしてください。")


def _select_nvenc_pair(candidates):
    """Probe candidates in order; return (chosen, infos).

    First pair whose ffmpeg really NVENC-encodes wins and later
    candidates are not probed.  If none encodes, the first
    candidate is chosen anyway (libx264 fallback upstream) and
    the combined reason is recorded on it.  Probe results are
    cached per ffmpeg path, so repeat tools() calls re-probe
    nothing."""
    infos=[]
    chosen=None
    for source,ffmpeg,ffprobe in candidates:
        if chosen is not None:
            infos.append(_candidate_info(source,ffmpeg,ffprobe,False))
            continue
        ok,_reason=probe_nvenc(ffmpeg)
        infos.append(_candidate_info(source,ffmpeg,ffprobe,True))
        if ok:
            chosen=(source,ffmpeg,ffprobe)
    if chosen is None:
        chosen=candidates[0]
        _note_other_candidate_failures(chosen[1],infos)
        # Refresh the chosen row so its reason carries the note.
        infos[0]=_candidate_info(chosen[0],chosen[1],chosen[2],True)
    return chosen,infos


def _fill_binary(kind,candidates):
    """Fill a missing ffmpeg/ffprobe beside an explicit partner.

    PATH first (the historical fill), then the candidate pairs
    in priority order.  Returns a validated path or None."""
    index=1 if kind=="ffmpeg" else 2
    found=shutil.which(kind)
    if found:
        try:
            return str(local_file(Path(found).resolve(strict=True)))
        except (MediaError,OSError):
            pass
    for candidate in candidates:
        return candidate[index]
    return None


def tools(ffmpeg=None,ffprobe=None,*,prefer_nvenc=True):
    """Resolve the (ffmpeg, ffprobe) pair to use.

    Explicit arguments are always respected and never probed
    away: both given -> used as-is; one given -> kept, and only
    the missing partner is filled (sibling binary first, then
    PATH / candidates; with an explicit ffprobe the ffmpeg side
    is still NVENC-selected among candidates).  With no explicit
    arguments the candidate pairs (GPU cache BtbN 8.1.4 first,
    then PATH, then C:\\ffmpeg\\bin) are NVENC-probed in order
    and the first pair that encodes is adopted; if none does,
    the first candidate is returned for the libx264 fallback
    instead of raising.  A single candidate, or
    prefer_nvenc=False (CPU policy / preview / ffprobe-only
    callers), skips probing entirely -- downstream encoder
    resolution probes when NVENC is actually wanted, and probe
    results are cached per ffmpeg path either way.  Raises the
    historical MediaError only when no complete pair exists."""
    if ffmpeg and ffprobe:
        pair=_validated_pair((ffmpeg,ffprobe))
        _record_tool_selection(
            [_candidate_info("明示指定",pair[0],pair[1],False)],
            "明示指定","明示指定のためプローブなし")
        return pair
    candidates=_tool_candidates()
    if ffmpeg:
        chosen_ffmpeg=str(local_file(Path(ffmpeg).resolve(strict=True)))
        sibling=None
        ffmpeg_p=Path(chosen_ffmpeg)
        for name in ("ffprobe.exe","ffprobe"):
            probe_p=ffmpeg_p.with_name(name)
            if probe_p.is_file():
                try:
                    sibling=str(local_file(probe_p.resolve(strict=True)))
                    break
                except (MediaError,OSError):
                    sibling=None
        chosen_ffprobe=sibling or _fill_binary("ffprobe",candidates)
        if not chosen_ffprobe:
            raise MediaError("既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）")
        _record_tool_selection(
            [_candidate_info("明示指定",chosen_ffmpeg,chosen_ffprobe,
                             False)],
            "明示指定","ffmpeg明示指定のためプローブなし")
        return chosen_ffmpeg,chosen_ffprobe
    if ffprobe:
        chosen_ffprobe=str(local_file(Path(ffprobe).resolve(strict=True)))
        if prefer_nvenc and len(candidates)>1:
            chosen,infos=_select_nvenc_pair(candidates)
            _record_tool_selection(infos,chosen[0],
                                   "ffprobe明示指定、ffmpegはNVENC選択")
            return chosen[1],chosen_ffprobe
        chosen_ffmpeg=(candidates[0][1] if candidates
                       else _fill_binary("ffmpeg",candidates))
        if not chosen_ffmpeg:
            raise MediaError("既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）")
        source=candidates[0][0] if candidates else "PATH"
        _record_tool_selection(
            [_candidate_info(source,chosen_ffmpeg,chosen_ffprobe,False)],
            source,"ffprobe明示指定")
        return chosen_ffmpeg,chosen_ffprobe
    if not candidates:
        raise MediaError("既存のFFmpegとffprobeをPATHに用意してください（自動DLなし）")
    if prefer_nvenc and len(candidates)>1:
        chosen,infos=_select_nvenc_pair(candidates)
        _record_tool_selection(infos,chosen[0])
        return chosen[1],chosen[2]
    chosen=candidates[0]
    note=("候補が1件のためプローブなし（NVENC要否は下流で判定）"
          if len(candidates)==1 else "prefer_nvenc=Falseのためプローブなし")
    _record_tool_selection(
        [_candidate_info(source,ff,fp,False)
         for source,ff,fp in candidates],chosen[0],note)
    return chosen[1],chosen[2]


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
# Serializes ladder runs so parallel callers (GUI + production,
# segment renders) never probe the same ffmpeg twice.
_NVENC_PROBE_LOCK=threading.Lock()
# fix36-D: NVIDIA driver version from nvidia-smi, queried at
# most once per process and only on probe failure (success
# reasons stay "").  {"known": False} = not queried yet; a
# queried-but-unavailable driver caches value None.
_DRIVER_VERSION_CACHE={"known":False,"value":None}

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
# fix43: CQ21 -> CQ24 + 22M cap (0026 still 34Mbps at CQ21;
# target ~20Mbps).  Fallback rungs move +3 likewise.
# fix46: Aimin 2026-12-13 says replay picture looks coarse;
# quality first again: CQ20 + 35M cap (expect roughly
# 28-35Mbps / ~1.5x the fix43 file size at 1080p60 game
# footage; segment + assemble are two encodes, so the cap
# must not starve either).  Fallback rungs +1 CQ.
NVENC_PROFILES=(
    ("p5_hq_vbr_cq18",
     ("-preset","p5","-tune","hq","-rc","vbr","-cq","18","-b:v","0","-maxrate","50M","-bufsize","100M")),
    ("p4_vbr_cq19_bf0",
     ("-preset","p4","-rc","vbr","-cq","19","-b:v","0","-maxrate","50M","-bufsize","100M","-bf","0")),
    ("medium_vbr_hq_cq19",
     ("-preset","medium","-rc","vbr_hq","-cq","19","-b:v","0","-maxrate","50M","-bufsize","100M")),
    ("medium_constqp_qp18",
     ("-preset","medium","-rc","constqp","-qp","18")),
    ("minimal_b35m",
     ("-b:v","35M")),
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

# fix36-A: on the PC all five fix35 candidates failed with
# "Invalid argument" and no packets, so the ladder now goes much
# wider before giving up.  Suspects beyond the codec head: the
# yuv420p pixel format (NVENC's native input is nv12), the null
# muxer combined with -video_track_timescale, individual tail
# options (-threads / -sc_threshold / -keyint_min), the GPU
# selection, profile/level negotiation, the rate-control mode,
# and the probe input itself (testsrc2 / size / frame count --
# the Trial recorder's probe is a 1-frame color source).
#
# Every candidate carries the EXACT production encode args it
# would be adopted with (head + tail); nvenc_encode_args()
# returns those and nothing probe-only.  In particular -vf
# format=nv12 can never be adopted as-is: production renders run
# a -filter_complex graph (and the stabilizer its own -vf), so a
# stray -vf in the encode args would break or replace them.  The
# production equivalent of format=nv12 is -pix_fmt nv12 in the
# tail, which makes FFmpeg insert the same conversion after the
# filter graph.  Candidates whose probe differs from production
# form (color / 1 frame / 720p / -vf / null output in the
# diagnostic group) are therefore only adopted after a
# confirmation encode: 1920x1080/60, the exact production args,
# written to a real .mp4 temp file (the production muxer family,
# so -video_track_timescale is exercised too) with a non-empty
# result.  A diagnostic pass whose confirmation fails is NOT
# adopted -- the ladder keeps going, so "probe passed, production
# dies" cannot happen through this path.
_NVENC_TAIL_NV12=("-threads","4","-pix_fmt","nv12","-g","60",
                  "-keyint_min","60","-sc_threshold","0","-bf","0",
                  "-video_track_timescale","60000")
# Tail-isolation variants: drop one suspect element at a time.
_NVENC_TAIL_NV12_NO_TIMESCALE=("-threads","4","-pix_fmt","nv12",
                               "-g","60","-keyint_min","60",
                               "-sc_threshold","0","-bf","0")
_NVENC_TAIL_NV12_NO_SCENECUT=("-threads","4","-pix_fmt","nv12",
                              "-g","60","-bf","0",
                              "-video_track_timescale","60000")
_NVENC_TAIL_NV12_NO_THREADS=("-pix_fmt","nv12","-g","60",
                             "-keyint_min","60","-sc_threshold","0",
                             "-bf","0",
                             "-video_track_timescale","60000")
# Minimal tails (no GOP/timescale/threads at all): still valid
# production args -- segments stay self-contained files and the
# concat/xfade assembly does not depend on the GOP length.
_NVENC_TAIL_MINIMAL_NV12=("-pix_fmt","nv12","-bf","0")
_NVENC_TAIL_MINIMAL_YUV420P=("-pix_fmt","yuv420p","-bf","0")

_NVENC_PROBE_INPUT="testsrc2=size=1920x1080:rate=60:duration=0.5"
# Confirmation input: 30 frames at the production size/rate from
# a color source (yuv420p, like the production filter graph's
# output), so a testsrc2-specific failure cannot veto a profile
# production could actually use.
_NVENC_CONFIRM_INPUT="color=s=1920x1080:r=60:d=0.5"
_GPU0=("-gpu","0")
_P5_HEAD,_P4_HEAD,_MEDIUM_VBR_HQ_HEAD,_MEDIUM_CONSTQP_HEAD,\
    _MINIMAL_HEAD=(head for _name,head in NVENC_PROFILES)

# Probe candidates in ladder order.  Each entry is
# (name, head, tail, lavfi input, probe-only extra args,
#  output "null"/"mp4", needs_confirmation).
# The first five are the fix35 ladder unchanged (production args
# at production size/rate, null muxer).  Then production-form
# variants (mp4 temp file) widening format/GPU/preset/rc/
# profile-level/tail, then diagnostic inputs that must pass the
# confirmation encode before adoption.
NVENC_PROBE_CANDIDATES=(
    # fix35 ladder (unchanged).
    *((name,head,_NVENC_VIDEO_TAIL,_NVENC_PROBE_INPUT,(),"null",False)
      for name,head in NVENC_PROFILES),
    # Production-form variants: nv12 / explicit GPU / old and new
    # presets / constqp, vbr and cbr / explicit profile+level.
    ("p5_hq_vbr_cq18_nv12_mp4",
     _P5_HEAD,_NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("medium_vbr_hq_cq19_nv12_gpu0_mp4",
     _MEDIUM_VBR_HQ_HEAD+_GPU0,_NVENC_TAIL_NV12,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    ("medium_constqp_qp18_nv12_gpu0_high42_mp4",
     _MEDIUM_CONSTQP_HEAD+_GPU0+("-profile:v","high",
                                 "-level:v","4.2"),
     _NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("fast_vbr_cq19_nv12_gpu0_mp4",
     ("-preset","fast","-rc","vbr","-cq","19","-b:v","0","-bf","0","-maxrate","50M","-bufsize","100M")
     +_GPU0,_NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("slow_constqp_qp18_nv12_gpu0_mp4",
     ("-preset","slow","-rc","constqp","-qp","18")+_GPU0,
     _NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("medium_cbr_b35m_nv12_gpu0_mp4",
     ("-preset","medium","-rc","cbr","-b:v","35M",
      "-maxrate","35M","-bufsize","70M")+_GPU0,
     _NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("medium_constqp_qp18_delay0_nv12_gpu0_mp4",
     _MEDIUM_CONSTQP_HEAD+_GPU0+("-delay","0"),
     _NVENC_TAIL_NV12,_NVENC_PROBE_INPUT,(),"mp4",False),
    ("minimal_b35m_nv12_gpu0_mp4",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_NV12,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    # Tail isolation with the minimal head: if one tail option is
    # what the driver/build rejects, exactly one of these passes
    # and production simply omits that option.
    ("minimal_b35m_nv12_gpu0_no_timescale_mp4",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_NV12_NO_TIMESCALE,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    ("minimal_b35m_nv12_gpu0_no_scenecut_mp4",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_NV12_NO_SCENECUT,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    ("minimal_b35m_nv12_gpu0_no_threads_mp4",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_NV12_NO_THREADS,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    ("minimal_b35m_gpu0_notail_nv12_mp4",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_MINIMAL_NV12,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    ("minimal_b35m_notail_yuv420p_mp4",
     _MINIMAL_HEAD,_NVENC_TAIL_MINIMAL_YUV420P,
     _NVENC_PROBE_INPUT,(),"mp4",False),
    # Diagnostic inputs (Trial-style color/1-frame, -vf nv12,
    # smaller size/rate).  Adoption requires the confirmation
    # encode with the exact production args; the probe-only
    # extras (-vf, -frames:v, small input) never reach production.
    ("trial_color_p5_1frame",
     _P5_HEAD,_NVENC_VIDEO_TAIL,"color=s=1920x1080:r=60:d=0.1",
     ("-frames:v","1","-an"),"null",True),
    ("vf_nv12_medium_constqp_qp20_gpu0",
     _MEDIUM_CONSTQP_HEAD+_GPU0,_NVENC_TAIL_NV12,
     _NVENC_PROBE_INPUT,("-vf","format=nv12","-an"),"mp4",True),
    ("color720p30_medium_constqp_qp20_nv12_gpu0",
     _MEDIUM_CONSTQP_HEAD+_GPU0,_NVENC_TAIL_NV12,
     "color=s=1280x720:r=30:d=0.5",("-an",),"mp4",True),
    ("testsrc720p30_minimal_b35m_nv12_gpu0",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_NV12,
     "testsrc2=size=1280x720:rate=30:duration=0.5",
     ("-an",),"mp4",True),
    ("color360p30_1frame_minimal_b35m_gpu0_notail_nv12",
     _MINIMAL_HEAD+_GPU0,_NVENC_TAIL_MINIMAL_NV12,
     "color=s=640x360:r=30:d=0.1",
     ("-frames:v","1","-an"),"null",True),
)


def _nvenc_args_for(profile):
    """Full production video args for one NVENC profile entry.

    Accepts the fix35 (name, head) shape (shared tail appended)
    and the fix36 candidate (name, head, tail) shape, so profiles
    seeded or adopted either way produce the exact args that were
    probed."""
    _name,head=profile[0],profile[1]
    tail=profile[2] if len(profile)>2 else _NVENC_VIDEO_TAIL
    return ["-c:v","h264_nvenc",*head,*tail]


# Lines worth quoting from a failed probe encode: the root cause
# (driver / API version / CUDA load / device) usually sits near
# the top, while the last lines are generic ("Invalid argument",
# "no packets").  Quoting only the tail -- the fix35 behaviour --
# hid exactly the line that tells the user what to fix.
_NVENC_CAUSE_RE=re.compile(
    r"nvenc|cuda|driver|api version|minimum required|cannot load|"
    r"no capable|no device|invalid argument|error while opening|"
    r"unsupported|not supported|incompatible|initiali[sz]|failed|"
    r"out of memory|operation not permitted|not implemented|"
    r"no packets|nothing was written|session",
    re.IGNORECASE)
_NVENC_LOG_PREFIX_RE=re.compile(r"^\[[^\]]*@\s*0x[0-9a-fA-F]+\]\s*")


def _nvenc_error_summary(stderr,returncode=None):
    """Cause-focused summary of one failed probe encode.

    Picks the driver/API/CUDA/NVENC lines from the whole stderr
    (first two + last two when there are many, so both the root
    cause and the final error survive), strips "[h264_nvenc @
    0x...]" prefixes, and de-duplicates.  Falls back to the last
    two lines, then to the exit code."""
    if isinstance(stderr,(bytes,bytearray)):
        text=bytes(stderr).decode("utf-8","replace")
    else:
        text=str(stderr or "")
    lines=[]
    for raw in text.splitlines():
        line=raw.strip()
        while True:
            stripped=_NVENC_LOG_PREFIX_RE.sub("",line).strip()
            if stripped==line:
                break
            line=stripped
        if line and line not in lines:
            lines.append(line)
    cause=[line for line in lines if _NVENC_CAUSE_RE.search(line)]
    if len(cause)>4:
        chosen=list(dict.fromkeys(cause[:2]+cause[-2:]))
    elif cause:
        chosen=cause
    else:
        chosen=lines[-2:]
    if not chosen:
        return f"終了コード {returncode}（エラー出力なし）"
    return "; ".join(chosen)[:700]


def _ffmpeg_version_line(stdout,stderr):
    """First banner line ("ffmpeg version ...") from a run.

    The -encoders call is made without -hide_banner precisely so
    its stderr banner carries the same first line `ffmpeg
    -version` prints, without a second process just to quote it
    in the failure reason."""
    for blob in (stderr,stdout):
        if isinstance(blob,(bytes,bytearray)):
            text=bytes(blob).decode("utf-8","replace")
        else:
            text=str(blob or "")
        for line in text.splitlines():
            line=line.strip()
            if line.startswith("ffmpeg version"):
                return line[:200]
    return ""


_NVENC_API_MISMATCH_RE=re.compile(
    r"required nvenc API version\.?\s*Required:\s*"
    r"([0-9]+(?:\.[0-9]+)?)\s*Found:\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE)
_NVENC_MIN_DRIVER_RE=re.compile(
    r"minimum required (?:Nvidia )?driver(?: for nvenc)?"
    r"(?: is)?\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)",re.IGNORECASE)


def _nvenc_generation_mismatch(text):
    """Generation mismatch parsed from FULL probe stderr, or None.

    fix36-D: an FFmpeg built against newer nv-codec-headers
    refuses NVENC on an older driver with lines like "Driver
    does not support the required nvenc API version. Required:
    13.1 Found: 13.0" / "The minimum required Nvidia driver for
    nvenc is 610.00 or newer".  That is not a settings problem
    and no profile ladder can fix it, so it is detected from the
    retained full error text (never from a truncated summary)
    and reported as {"required_api", "found_api",
    "minimum_driver"} with missing parts as None."""
    if isinstance(text,(bytes,bytearray)):
        text=bytes(text).decode("utf-8","replace")
    text=str(text or "")
    api=_NVENC_API_MISMATCH_RE.search(text)
    driver=_NVENC_MIN_DRIVER_RE.search(text)
    if not api and not driver:
        return None
    minimum=None
    if driver:
        value=float(driver.group(1))
        minimum=str(int(value)) if value==int(value) else str(value)
    return {"required_api":api.group(1) if api else None,
            "found_api":api.group(2) if api else None,
            "minimum_driver":minimum}


def _nvidia_driver_version():
    """NVIDIA driver version via nvidia-smi, or None.

    Cached per process (including "unavailable"), queried only
    when nvidia-smi is on PATH, and never raises: a missing
    tool, timeout or unparsable output is simply None and the
    caller records nothing.  fix36-D: knowing the installed
    driver (e.g. 582.xx) next to a build demanding 610 is what
    proves a generation mismatch in QA instead of guessing."""
    if _DRIVER_VERSION_CACHE["known"]:
        return _DRIVER_VERSION_CACHE["value"]
    value=None
    exe=shutil.which("nvidia-smi")
    if exe:
        try:
            p=subprocess.run(
                [exe,"--query-gpu=driver_version",
                 "--format=csv,noheader"],
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,timeout=10,check=False,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            out=p.stdout
            if isinstance(out,(bytes,bytearray)):
                out=bytes(out).decode("utf-8","replace")
            match=re.search(r"\d+\.\d+(?:\.\d+)?",str(out or ""))
            if p.returncode==0 and match:
                value=match.group(0)
        except (OSError,subprocess.TimeoutExpired):
            value=None
    _DRIVER_VERSION_CACHE.update(known=True,value=value)
    return value


def _nvenc_failure_guidance(version_line,detail="",mismatch=None,
                            driver_version=None):
    """Japanese next steps appended to every probe failure.

    Names the two things that actually fix an all-candidates
    failure -- the NVIDIA driver and the FFmpeg build -- since a
    newer FFmpeg (built against newer nv-codec-headers) refuses
    to open NVENC on an older driver with only "Invalid
    argument" to show for it.  fix36-D: a detected generation
    mismatch gets specific guidance instead of a generic
    "update the driver", which for Pascal (580-series ceiling)
    can never reach a 610 floor: use the GPU ffmpeg build
    (BtbN 8.1.4, floor 570) and keep the driver at 570+."""
    text=f"ffmpeg: {version_line or '不明（取得できませんでした）'}。"
    if driver_version:
        text+=f"NVIDIAドライバ版: {driver_version}。"
    if mismatch:
        need=[]
        if mismatch.get("required_api"):
            need.append(f"NVENC API {mismatch['required_api']}"
                        +(f"（現在のドライバは{mismatch['found_api']}）"
                          if mismatch.get("found_api") else ""))
        if mismatch.get("minimum_driver"):
            need.append(f"ドライバ{mismatch['minimum_driver']}以上")
        text+=("世代不一致です: このffmpegビルドは"
               +"／".join(need or ["新しいドライバ"])
               +"を要求しています。対処: GPU用ffmpegビルド"
               "（BtbN 8.1.4等、ドライバ下限570以下）を使って"
               "ください。NVIDIAドライバは570以上にしてください"
               "（GTX 10シリーズ等のPascalは580系が上限で、"
               "610系には上げられません）。")
        minimum=mismatch.get("minimum_driver")
        if minimum and float(minimum)>580:
            text+=("このビルドの下限はPascalの上限を超えるため、"
                   "ドライバ更新だけではNVENCは使えません。")
        elif minimum:
            text+=("この下限ならドライバ更新でも届く可能性があります。")
        return text
    text+=("対処: (1) NVIDIAドライバをお使いのGPU用の最新版に"
           "更新してください（570以上。新しいffmpegは新しい"
           "ドライバを要求し、古いドライバではNVENCが開けません）。"
           "(2) ffmpegビルドを確認してください"
           "（GPU用ffmpegビルド＝BtbN 8.1.4等か、h264_nvenc対応"
           "ビルドか）。")
    if re.search(r"api version|minimum required|driver",
                 detail or "",re.IGNORECASE):
        text+=("エラーにドライバ/APIバージョンの記載があるため、"
               "まず(1)のドライバ更新が最有力です。")
    return text


def probe_nvenc(ffmpeg):
    """Actually try short NVENC encodes down the candidate ladder.

    An encoder list entry is NOT proof: this VM's FFmpeg lists
    h264_nvenc but has no NVIDIA GPU, so a list check alone (the
    Trial app's gpu_encoder_available) would lie.  Each candidate
    in NVENC_PROBE_CANDIDATES is really encoded -- the fix35 five
    at the production size/rate first, then nv12/-gpu 0/preset/
    rate-control/profile-level/tail variants to a real .mp4, then
    diagnostic inputs (color, 1 frame, 720p, -vf format=nv12)
    that must additionally pass a confirmation encode with the
    exact production args before adoption -- and the first that
    succeeds is adopted and cached per ffmpeg path for the
    process lifetime, so a production probes at most once.

    Returns (ok, reason): ok is True when some candidate encoded;
    reason is "" then, and on failure a Japanese summary carrying
    how many candidates were tried, the cause lines from the
    FFmpeg errors (driver/API version/CUDA, not just the generic
    tail), the ffmpeg version line, and driver/build guidance, so
    the libx264 fallback is explainable in QA/logs.  The adopted
    profile is available via nvenc_encode_args() /
    nvenc_profile_name().
    """
    path=str(ffmpeg)
    with _NVENC_PROBE_LOCK:
        if path not in _NVENC_PROBE_CACHE:
            _NVENC_PROBE_CACHE[path]=_probe_nvenc_once(path)
        result=_NVENC_PROBE_CACHE[path]
    return result["ok"],result["reason"]


def nvenc_probe_detail(ffmpeg):
    """Full cached probe record for QA/logs, or None if unprobed.

    Never probes.  Carries ok/reason/tried, the adopted profile
    name, the ffmpeg version line, the NVIDIA driver version
    (when nvidia-smi provided one), any detected generation
    mismatch, and ``errors``: the FULL stderr text of every
    failed candidate encode (fix36-D -- the decisive driver/API
    line must survive, not just a tail summary)."""
    cached=_NVENC_PROBE_CACHE.get(str(ffmpeg))
    if not cached:
        return None
    profile=cached.get("profile")
    mismatch=cached.get("generation_mismatch")
    return {"ok":cached.get("ok"),"reason":cached.get("reason",""),
            "tried":cached.get("tried",0),
            "profile_name":profile[0] if profile else None,
            "ffmpeg_version":cached.get("ffmpeg_version",""),
            "driver_version":cached.get("driver_version"),
            "generation_mismatch":dict(mismatch) if mismatch else None,
            "errors":[dict(error)
                      for error in cached.get("errors") or []]}


def _probe_nvenc_once(ffmpeg):
    """One ladder run; returns the cache dict (see probe_nvenc).

    fix36-D: every failed encode's FULL stderr is retained in
    the cache dict's ``errors`` (candidate name, returncode,
    full text) and scanned for a driver/API generation
    mismatch; the reason carries the mismatch guidance and the
    nvidia-smi driver version when available, so QA records
    proof instead of a truncated tail."""
    def fail(reason,tried=0,errors=None,version_line="",
             mismatch=None,driver_version=None):
        return {"ok":False,"reason":reason,"profile":None,
                "tried":tried,"errors":errors or [],
                "ffmpeg_version":version_line,
                "driver_version":driver_version,
                "generation_mismatch":mismatch}
    def full_text(blob):
        if isinstance(blob,(bytes,bytearray)):
            return bytes(blob).decode("utf-8","replace")
        return str(blob or "")
    try:
        # No -hide_banner: the banner's first line is the
        # `ffmpeg -version` line quoted in failure reasons.
        p=subprocess.run([str(ffmpeg),"-encoders"],
                         stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL,timeout=30,check=False)
    except (OSError,subprocess.TimeoutExpired) as exc:
        driver=_nvidia_driver_version()
        return fail("NVENC のエンコーダ一覧を確認できませんでした"
                    "（試した候補0件）。"
                    +_nvenc_failure_guidance(
                        "",driver_version=driver),
                    errors=[{"candidate":"-encoders",
                             "returncode":None,"stderr":str(exc)}],
                    driver_version=driver)
    version_line=_ffmpeg_version_line(p.stdout,p.stderr)
    if b"h264_nvenc" not in (p.stdout or b""):
        driver=_nvidia_driver_version()
        return fail("h264_nvenc が FFmpeg のエンコーダ一覧にありません"
                    "（試した候補0件）。"
                    +_nvenc_failure_guidance(
                        version_line,driver_version=driver),
                    errors=[{"candidate":"-encoders",
                             "returncode":p.returncode,
                             "stderr":full_text(p.stderr)}],
                    version_line=version_line,driver_version=driver)
    # Actually encode with each candidate in ladder order.  A
    # missing driver/GPU, or an option the GPU generation or the
    # FFmpeg build rejects, fails here even though the encoder is
    # listed -- then the next candidate is tried instead of
    # giving up on NVENC entirely.  Identical argv (a confirmation
    # encode that duplicates an earlier candidate) is never run
    # twice.
    failures=[]  # (candidate name, error summary) in ladder order
    errors=[]    # full stderr per failed encode (fix36-D)
    attempted=set()
    with tempfile.TemporaryDirectory(prefix="ac-nvenc-probe-") as tmp:
        for index,candidate in enumerate(NVENC_PROBE_CANDIDATES):
            name,head,tail,source,extra,output,confirm=candidate
            profile=(name,head,tail)
            ok,detail,stderr,returncode=_run_nvenc_probe_encode(
                ffmpeg,source,extra,_nvenc_args_for(profile),output,
                tmp,index,attempted)
            if ok and confirm:
                # Diagnostic pass only: adopt solely if the exact
                # production args also encode at production
                # size/rate into a real .mp4.
                ok,detail,stderr,returncode=_run_nvenc_probe_encode(
                    ffmpeg,_NVENC_CONFIRM_INPUT,("-an",),
                    _nvenc_args_for(profile),"mp4",tmp,index,attempted)
                if not ok:
                    detail=f"本番確認エンコード失敗: {detail}"
                    name=f"{name}（本番確認）"
            if ok:
                return {"ok":True,"reason":"","profile":profile,
                        "tried":index+1,"errors":errors,
                        "ffmpeg_version":version_line,
                        "driver_version":(_DRIVER_VERSION_CACHE["value"]
                                          if _DRIVER_VERSION_CACHE["known"]
                                          else None),
                        "generation_mismatch":None}
            failures.append((name,detail))
            errors.append({"candidate":name,"returncode":returncode,
                           "stderr":stderr})
    last_detail=failures[-1][1] if failures else ""
    # Group identical causes so the reason stays readable when
    # every candidate dies the same way (the usual driver case).
    grouped={}
    for name,detail in failures:
        grouped.setdefault(detail,[]).append(name)
    def _names(names):
        shown=", ".join(names[:4])
        return shown+(f" ほか{len(names)-4}件" if len(names)>4 else "")
    causes=" / ".join(
        f"{detail}（候補: {_names(names)}）"
        for detail,names in list(grouped.items())[:8])
    if len(grouped)>8:
        causes+=f" / ほか{len(grouped)-8}種類のエラー"
    # Generation mismatch from the FULL retained stderr; when
    # several candidates report one, the highest driver floor
    # is the decisive requirement.
    mismatches=[m for m in (_nvenc_generation_mismatch(e["stderr"])
                            for e in errors) if m]
    mismatch=max(mismatches,
                 key=lambda m: float(m["minimum_driver"] or 0),
                 default=None)
    driver=_nvidia_driver_version()
    return fail("NVENC のテストエンコードに全て失敗しました"
                f"（試した候補{len(NVENC_PROBE_CANDIDATES)}件、"
                f"最後のエラー: {last_detail}）。"
                f"候補ごとの原因: {causes}。"
                +_nvenc_failure_guidance(version_line,causes,
                                         mismatch=mismatch,
                                         driver_version=driver),
                tried=len(NVENC_PROBE_CANDIDATES),errors=errors,
                version_line=version_line,mismatch=mismatch,
                driver_version=driver)


def _run_nvenc_probe_encode(ffmpeg,source,extra,encode_args,output,
                            tmp,index,attempted):
    """One probe encode.

    Returns (ok, error summary, full stderr text, returncode);
    the full text is retained by the caller (fix36-D) so the
    decisive driver/API line is never truncated away.
    ``output`` is "null" (discard) or "mp4" (a temp file in
    ``tmp``, removed with it; a zero-byte result counts as
    failure even on exit code 0 -- "no packets" must never be
    adopted).  An argv already in ``attempted`` is not re-run."""
    if output=="mp4":
        target=str(Path(tmp)/f"probe-{index}.mp4")
        argv=[str(ffmpeg),"-hide_banner","-v","error","-nostdin",
              "-y","-f","lavfi","-i",source,*extra,*encode_args,
              target]
    else:
        argv=[str(ffmpeg),"-hide_banner","-v","error","-nostdin",
              "-f","lavfi","-i",source,*extra,*encode_args,
              "-f","null","-"]
    signature=tuple(argv[:-1])+(output,)
    if signature in attempted:
        detail="同じ組み合わせは試行済みで失敗しています"
        return False,detail,detail,None
    attempted.add(signature)
    try:
        p=subprocess.run(argv,stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL,timeout=30,check=False)
    except subprocess.TimeoutExpired:
        detail="テストエンコードが時間上限に達しました"
        return False,detail,detail,None
    except OSError as exc:
        detail=f"テストエンコードを実行できませんでした（{exc}）"
        return False,detail,detail,None
    stderr=p.stderr
    if isinstance(stderr,(bytes,bytearray)):
        stderr=bytes(stderr).decode("utf-8","replace")
    else:
        stderr=str(stderr or "")
    if p.returncode!=0:
        return False,_nvenc_error_summary(p.stderr,p.returncode),\
            stderr,p.returncode
    if output=="mp4":
        try:
            size=Path(target).stat().st_size
        except OSError:
            size=0
        if size<=0:
            return False,_nvenc_error_summary(
                p.stderr,p.returncode)+"; 出力mp4が空です（パケット無し）",\
                stderr,p.returncode
    return True,"",stderr,p.returncode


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


def nvenc_cq_encode_args(ffmpeg,cq):
    """NVENC encode args at a caller-chosen CQ (fix59 speed).

    Intermediate encodes (game-recording WebM->MP4 conversion,
    multi-angle composite) used libx264 CRF12/14 on CPU and
    dominated production time.  They now encode on the GPU at
    their own quality target (cq16 / cq18) while keeping the
    adopted profile's preset / rate-control form / tail -- the
    exact combination the probe ladder proved this GPU+driver
    accepts (a hand-written ``-preset p5 -tune hq`` would die
    again on the Pascal card the ladder exists for).  Only the
    quality value is rewritten (-cq, or -qp on the constqp
    rung) and the production bitrate cap (-maxrate/-bufsize)
    is dropped: these are temporary intermediates that get
    re-encoded, so the CQ alone must decide quality, exactly
    like the uncapped libx264 CRF they replace.  The minimal
    fixed-bitrate rung has no CQ knob; it is returned unchanged
    with ``cq_applied`` False rather than inventing options
    that rung's adoption proved the GPU rejects.

    Returns {"args": [...], "profile_name": str,
    "cq": int|None, "cq_applied": bool}, or None when no
    profile could be adopted (caller falls back to libx264
    and can quote probe_nvenc's cached reason)."""
    if isinstance(cq,bool) or not isinstance(cq,int) \
            or not 0<=cq<=51:
        raise ValueError(f"NVENC cq が不正です: {cq!r}")
    profile=_adopted_nvenc_profile(ffmpeg)
    if profile is None:
        return None
    name,head=profile[0],list(profile[1])
    tail=profile[2] if len(profile)>2 else _NVENC_VIDEO_TAIL
    out=[];applied=False;i=0
    while i<len(head):
        arg=head[i]
        if arg in ("-maxrate","-bufsize") and i+1<len(head):
            i+=2;continue
        if arg in ("-cq","-qp") and i+1<len(head):
            out+=[arg,str(cq)];applied=True;i+=2;continue
        out.append(arg);i+=1
    return {"args":["-c:v","h264_nvenc",*out,*tail],
            "profile_name":name,
            "cq":cq if applied else None,
            "cq_applied":applied}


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


# fix63 common-processing cache: the two versions (and the
# plan check before them) probe the same music/recording and
# decode the same music for beat analysis.  Results are
# cached by file identity (path + size + mtime_ns), so a
# changed file always misses; production inputs are
# immutable while a job runs.  Bounded and lock-guarded
# (segment renders probe from worker threads).
_PROBE_CACHE={}
_DECODE_CACHE={}
_CACHE_LOCK=threading.Lock()
_CACHE_MAX=16


def _file_identity(path):
    try:
        stat=Path(path).stat()
    except OSError:
        return None
    return (str(Path(path).resolve()),stat.st_size,stat.st_mtime_ns)


def _cache_get(cache,key):
    if key is None:
        return None
    with _CACHE_LOCK:
        return cache.get(key)


def _cache_put(cache,key,value):
    if key is None:
        return
    with _CACHE_LOCK:
        if len(cache)>=_CACHE_MAX:
            cache.pop(next(iter(cache)))
        cache[key]=value


def probe(path, ffprobe, count=False):
    if path is None or (isinstance(path,str) and not path.strip()):
        raise MediaError("調べるファイルのパスが空です")
    if not ffprobe or (isinstance(ffprobe,str) and not ffprobe.strip()):
        raise MediaError("ffprobe が指定されていません")
    identity=_file_identity(path)
    key=(identity,str(ffprobe),bool(count)) if identity else None
    cached=_cache_get(_PROBE_CACHE,key)
    if cached is not None:
        # Deep-copy via JSON round-trip: callers may mutate.
        return json.loads(json.dumps(cached))
    cmd=[ffprobe,"-v","error","-protocol_whitelist","file,pipe","-show_streams","-show_format","-of","json"]
    if count:cmd+=["-count_frames"]
    p=call(cmd+[str(path)],timeout=1200 if count else 60)
    result=json.loads(p.stdout)
    _cache_put(_PROBE_CACHE,key,result)
    return json.loads(json.dumps(result))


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
    identity=_file_identity(path)
    key=("pcm",identity,str(ffmpeg),seconds,start) if identity else None
    cached=_cache_get(_DECODE_CACHE,key)
    if cached is not None:
        return cached.copy()
    p = call([ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-ss", f"{start:.9f}", "-protocol_whitelist", "file,pipe", "-i", path,
              "-t", f"{seconds:.9f}", "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "11025",
              "-f", "f32le", "-"], timeout=180)
    pcm=np.frombuffer(p.stdout, dtype="<f4")
    _cache_put(_DECODE_CACHE,key,pcm)
    return pcm.copy()


def decode_music(path,ffmpeg,seconds,start=0.):
    seconds=_finite_number(seconds,"楽曲分析秒数")
    start=_finite_number(start,"楽曲分析開始位置")
    if not 4<=seconds<=900 or start<0:raise MediaError("楽曲分析範囲は4〜900秒です")
    # fix63: one decode path (decode_pcm, cached) plus a
    # cached beat analysis -- both versions and any re-plan
    # of the same track reuse them instead of re-decoding
    # and re-analysing the whole song.
    identity=_file_identity(path)
    key=("music",identity,str(ffmpeg),seconds,start) if identity else None
    cached=_cache_get(_DECODE_CACHE,key)
    if cached is not None:
        return copy.deepcopy(cached)
    result=analyze_pcm(decode_pcm(path,ffmpeg,seconds,start))
    _cache_put(_DECODE_CACHE,key,result)
    return copy.deepcopy(result)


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
    vf=("fps=60,scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,"
        "setsar=1,format=yuv420p,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:black:eval=frame,setsar=1,"
        f"eq=contrast={contrast:.5f}:saturation={sat:.5f},format=yuv420p,"
        f"trim=end_frame={n},setpts=PTS-STARTPTS")
    af=f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad,atrim=duration={d},asetpts=PTS-STARTPTS"
    # One shot per process, normalized H264 + lossless PCM, bounded threads.
    call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-ss",_sec(shot["source_start"]),
        "-protocol_whitelist","file,pipe","-i",source,"-t",d,"-map","0:v:0","-map","0:a:0","-vf",vf,"-af",af,
        "-filter_threads","2","-threads","4","-c:v","libx264","-preset","fast","-crf","16",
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
    # fix63: loudnorm analysis rides the same decode pass
    # (volumedetect first, so peak/mean describe the file as
    # written), so correct_loudness no longer needs its own
    # full-file measurement pass afterwards.
    q=call([ffmpeg,"-hide_banner","-v","info","-xerror","-nostdin","-protocol_whitelist","file,pipe","-i",path,"-map","0:v:0","-map","0:a:0","-af","volumedetect,loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json","-f","null","-"],timeout=1200)
    log=q.stderr.decode("utf-8","replace")
    peak=re.findall(r"max_volume:\s*(-?(?:\d+(?:\.\d+)?|inf)) dB",log)
    mean=re.findall(r"mean_volume:\s*(-?(?:\d+(?:\.\d+)?|inf)) dB",log)
    peak_db=float(peak[-1]) if peak else None;mean_db=float(mean[-1]) if mean else None
    checks["audio_non_silent"]=mean_db is not None and mean_db>-55
    checks["audio_headroom"]=peak_db is not None and peak_db<=-.1
    if not all(checks.values()):raise MediaError("output QA HOLD: "+json.dumps(checks))
    return {"status":"PASS_OBJECTIVE_MEDIA_QA","checks":checks,"frames":frames,
            "fps":fps,"video_seconds":vd,"audio_seconds":ad,"audio_peak_db":peak_db,
            "audio_mean_db":mean_db,"loudness_lufs":_loudnorm_input_i(log),
            "aspect":aspect,"visual_quality":"NOT_RUN_REAL_LOL","game_audio_isolation":"NOT_RUN"}


def _loudnorm_input_i(log):
    found=re.findall(r'"input_i"\s*:\s*"(-?[0-9]+(?:\.[0-9]+)?)"',log)
    if not found:
        return None
    value=float(found[-1])
    return value if np.isfinite(value) and -70.0<value<0.0 else None

# fix43 loudness second pass (0026 measured -12.7 LUFS against
# the -14 single-pass loudnorm target; 2301 -12.5): single-pass
# loudnorm is dynamic and lands ~1.3dB hot on this mix.  The
# finished candidate is measured and, when off by >0.3dB, a
# linear gain correction (video stream copy, limiter after)
# shifts integrated loudness exactly without pumping.  Any
# failure keeps the original candidate -- loudness polish must
# never stop a production.
AUDIO_TARGET_LUFS=-14.0

def measure_loudness_lufs(path,ffmpeg):
    """Integrated loudness (LUFS) via loudnorm analysis, or None."""
    try:
        q=call([ffmpeg,"-hide_banner","-v","info","-nostdin",
                "-protocol_whitelist","file,pipe","-i",str(path),
                "-map","0:a:0","-af",
                "loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json",
                "-f","null","-"],timeout=600)
        return _loudnorm_input_i(q.stderr.decode("utf-8","replace"))
    except Exception:
        return None

def correct_loudness(path,ffmpeg,target=AUDIO_TARGET_LUFS,measured=None):
    """Measure + linear-gain correct candidate in place.

    Returns a QA dict; never raises.  Correction is clamped to
    +-6dB and skipped within 0.3dB of target.  `measured`
    (fix63) is a loudness value already taken from this exact
    file by verify_output's decode pass; when given, the
    separate measurement pass is skipped."""
    if measured is None:
        measured=measure_loudness_lufs(path,ffmpeg)
    if measured is None:
        return {"loudness_lufs":None,"loudness_correction_db":0.0,
                "loudness_status":"measure_failed"}
    delta=round(max(-6.0,min(6.0,target-measured)),2)
    if abs(delta)<=0.3:
        return {"loudness_lufs":measured,
                "loudness_correction_db":0.0,
                "loudness_status":"within_tolerance"}
    path=Path(path)
    corrected=prepare_candidate(path.with_name(path.stem+"-loud.mp4"))
    try:
        call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n",
              "-protocol_whitelist","file,pipe","-i",str(path),
              "-map","0:v:0","-map","0:a:0","-c:v","copy",
              # fix66: plain limiter, auto level off (it re-gained
              # the whole track), ceiling at the -1dBTP target.
              "-af",f"volume={delta:.2f}dB,{FINAL_LIMITER}",
              "-c:a","aac","-b:a","320k","-ar","48000","-ac","2",
              "-movflags","+faststart",str(corrected)],timeout=1200)
        verify_candidate(corrected)
        os.replace(corrected,path)
    except Exception:
        try:
            corrected.unlink(missing_ok=True)
        except OSError:
            pass
        return {"loudness_lufs":measured,
                "loudness_correction_db":0.0,
                "loudness_status":"correction_failed"}
    return {"loudness_lufs":round(measured+delta,2),
            "loudness_measured_before_lufs":measured,
            "loudness_correction_db":delta,
            "loudness_status":"corrected"}


def _music_fade_filter(total_seconds):
    """(filter fragment, fade seconds) for the legacy render mix.

    fix36-E: the old media.render path cut the music mid-phrase
    at the end; fade the final mix (music + game audio, after
    the limiter) out over the last 1.2s like production_render's
    finale fade.  Degenerate totals get no fade."""
    try:
        total=float(total_seconds)
    except (TypeError,ValueError):
        return "",0.0
    if not np.isfinite(total) or total<=0:
        return "",0.0
    fade=round(min(1.2,total/2),3)
    if fade<0.05:
        return "",0.0
    return f",afade=t=out:st={total-fade:.3f}:d={fade:.3f}:curve=hsin",fade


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
        # fix66: the shared stable mix (music constant at the base
        # level here -- this legacy path has no presentation
        # envelope/ducking -- game audio foreground at kills with
        # compressor+limiter, -14 LUFS loudnorm, plain limiter).
        # Segment game audio joins by concat demuxer with exact
        # per-segment durations, so no silence is inserted at
        # shot boundaries.
        fade_filter,fade_seconds=_music_fade_filter(float(d))
        ag=";".join(audio_mix_parts(
            "0:a", "1:a", float(d), shots=shots,
            fade_filter=fade_filter))
        emit(85,"楽曲・ゲーム音を合成中")
        call([ffmpeg,"-hide_banner","-v","error","-nostdin","-n","-f","concat","-safe","1","-protocol_whitelist","file,pipe","-i",lst,
              "-ss",f"{music_start:.9f}","-protocol_whitelist","file,pipe","-i",music,"-filter_complex",ag,"-map","0:v:0","-map","[a]",
              "-t",d,"-c:v","copy","-c:a","aac","-b:a","320k","-ar","48000","-ac","2",
              "-movflags","+faststart",candidate],timeout=1200,
             progress_fraction=lambda f:emit(85+10*f,"楽曲・ゲーム音を合成中"),
             total_seconds=float(d))
        verify_candidate(candidate,expected_seconds=float(d),ffprobe=ffprobe)
        loudness=correct_loudness(candidate,ffmpeg)
        emit(96,"出力品質を検証中")
        qa=verify_output(candidate,plan["duration_frames"],ffmpeg,ffprobe)
        try:source_fps=float(Fraction(source_video["avg_frame_rate"]))
        except (KeyError,ValueError,ZeroDivisionError):source_fps=None
        qa["source_video"]={"width":source_video.get("width"),"height":source_video.get("height"),
                            "avg_fps":source_fps,"scaled_or_padded":(source_video.get("width"),source_video.get("height"))!=(1920,1080),
                            "fps_normalized":source_fps is None or abs(source_fps-60)>.03}
        qa["music_and_game_mix"]="source_audio_plus_continuous_music"
        qa["audio_fade_out_seconds"]=fade_seconds
        qa.update(loudness)
        selection=tool_selection_detail()
        if selection:qa["ffmpeg_selection"]=selection
        # Same-directory file link is create-only, even if a competing file appears.
        try:os.link(candidate,out)
        except OSError as e:raise MediaError("新規出力の安全な確定に失敗しました（既存ファイルは未変更）") from e
    return qa
