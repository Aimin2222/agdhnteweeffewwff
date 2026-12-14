# -*- coding: utf-8 -*-
"""Roast-commentary highlight material export (standalone app).

Independent implementation: no montage-app imports or reference;
replay API, scan, camera, filming and joining are all own code
in this folder (replay_api.py + this module).

Aimin's decision (2026-12-14): template roast scripts are garbage.
The app therefore does NOT write commentary or synthesize voice.
It only films every kill / death / assist scene of the selected
player from the ROFL (normal top view following the target, HUD
visible so Muse can read HP/items/cooldowns from the footage)
and exports:

* ``<name>_roast_material.mp4``  1080p60, no burned-in text
  (Aimin 2026-12-14: top-left / bottom-right text unwanted;
  scene info lives in the JSON only)
* ``<name>_roast_events.json``   event facts + where each scene
  sits inside the material video

Aimin drops both files into the Muse; Muse watches the
footage, writes the roast (skill usage, positioning, ...), and
produces the voiced/subtitled final video there.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

SCHEMA = "AC_ROAST_MATERIAL_V1"
PRE_SECONDS = 10.0    # context before the event (skill usage etc.)
POST_SECONDS = 6.0    # aftermath
FPS = 60

# Full-match material (Aimin 2026-12-14): scan and filming in
# ONE playback (events/timeline polled while recording; the
# earlier scan-then-film two-pass flow was rejected the same
# day).  The whole replay is filmed in chunks so progress /
# black-frame checks /
# camera re-apply happen per chunk and one failure does not lose
# a 30-minute take.  Filming may run at replay speed > 1 (Aimin:
# 8x is fine); the recorded chunk is then stretched back to match
# duration (setpts by the *measured* duration ratio), so in the
# exported material video_time == match_time always.  The cost
# of speed is temporal resolution: at speed N the source holds
# one distinct frame per N/60 match-seconds (effective FPS =
# 60/N; 8x -> 7.5fps), which no post-processing can undo.  The
# speed used is recorded in the events JSON.
FULL_CHUNK_SECONDS = 180.0
CAPTURE_SPEEDS = (1.0, 2.0, 4.0, 8.0)
DEFAULT_CAPTURE_SPEED = 8.0

# HUD needed for commentary: skill icons/cooldowns + HP/MP +
# items (bottom bar), minimap, top score/gold bar, team frames,
# champion/minion/structure/ward health bars.  Chat, replay
# timeline bar and the big scoreboard overlay only hide the
# game, so they are turned off.  Applied best-effort in its own
# render call (unknown fields must never break the proven
# camera call) and read back into the log / JSON.
HUD_FIELDS = {
    "interfaceAll": True,
    "interfaceMinimap": True,
    "interfaceFrames": True,
    "interfaceTarget": True,
    "interfaceScoreboard": False,
    "interfaceChat": False,
    "interfaceTimeline": False,
    "interfaceReplay": False,
    "interfaceAnnounce": False,
    "healthBarChampions": True,
    "healthBarMinions": True,
    "healthBarStructures": True,
    "healthBarWards": True,
}


def _timeline_unavailable():
    from .replay_api import TIMELINE_UNAVAILABLE
    return list(TIMELINE_UNAVAILABLE)


def apply_hud(api, progress=lambda line: None):
    """Apply commentary HUD settings; never fail filming on it."""
    try:
        api.set_render(**HUD_FIELDS)
        state = api.render()
        shown = {k: state.get(k) for k in HUD_FIELDS
                 if isinstance(state, dict) and k in state}
        progress(f"HUD設定：{shown if shown else '読み戻しなし'}")
        return shown
    except Exception as exc:
        progress(f"HUD設定を適用できませんでした（撮影は続行）：{exc}")
        return {}


def effective_fps(speed):
    return FPS / float(speed)


def plan_full_chunks(match_length, chunk_seconds=FULL_CHUNK_SECONDS):
    """Whole-match filming segments [0, length] in chunks."""
    length = float(match_length or 0)
    if length <= 0:
        raise RoastMaterialError("試合の長さが分かりませんでした")
    segments = []
    start = 0.0
    while start < length - 0.01:
        end = min(length, start + float(chunk_seconds))
        segments.append({"index": len(segments), "start": start,
                         "end": end, "duration": end - start,
                         "video_start": start, "scenes": []})
        start = end
    return segments


def normalize_vf(measured_duration, target_duration):
    """ffmpeg vf stretching a filmed chunk to match duration.

    Uses the measured container duration, so it corrects both
    speed filming (measured ~= target/speed) and stretched
    frame-stepped timestamps (measured >> target).
    """
    base = f"fps={FPS},scale=1920:1080,format=yuv420p,setsar=1"
    try:
        measured = float(measured_duration)
        target = float(target_duration)
    except (TypeError, ValueError):
        return base
    if measured <= 0 or target <= 0:
        return base
    ratio = target / measured
    if abs(ratio - 1.0) < 0.02:
        return base
    return f"setpts=PTS*{ratio:.6f}," + base


class RoastMaterialError(RuntimeError):
    """Material export failed."""


def _norm(name):
    return re.sub(r"\s+", "", str(name or "")).casefold()


def _aliases(player):
    if player is None:
        return set()
    if hasattr(player, "aliases"):
        try:
            # aliases() includes champion names; events carry
            # player names, and a mirror match would make the
            # champion alias match the opponent.  Drop champion
            # aliases only -- the summoner name is the identity.
            drop = {_norm(getattr(player, "champion", "")),
                    _norm(getattr(player, "champion_raw", ""))}
            return {a for a in player.aliases() if a not in drop}
        except Exception:
            pass
    values = []
    for key in ("name", "riot_id", "summoner"):
        values.append(player.get(key, "") if isinstance(player, dict)
                      else getattr(player, key, ""))
    out = set()
    for value in values:
        if value:
            out.add(_norm(value))
            if "#" in str(value):
                out.add(_norm(str(value).split("#")[0]))
    return out


def _field(player, key):
    if isinstance(player, dict):
        return player.get(key, "")
    return getattr(player, key, "")


def extract_scenes(events, player, players):
    """Kill/death/assist scenes for the target, in match order."""
    target = _aliases(player)
    by_alias = {}
    for p in players or []:
        for alias in _aliases(p):
            by_alias.setdefault(alias, p)

    def champion(name):
        owner = by_alias.get(_norm(name))
        if owner is not None:
            return _field(owner, "champion") or str(name)
        return str(name)

    rows = []
    for raw in events or []:
        if not isinstance(raw, dict):
            continue
        if "EventName" in raw:
            if raw.get("EventName") != "ChampionKill":
                continue
            row = {"event_id": raw.get("EventID"),
                   "time": raw.get("EventTime"),
                   "killer": raw.get("KillerName"),
                   "victim": raw.get("VictimName"),
                   "assisters": raw.get("Assisters") or []}
        else:
            row = {"event_id": raw.get("event_id"),
                   "time": raw.get("time"),
                   "killer": raw.get("killer"),
                   "victim": raw.get("victim"),
                   "assisters": raw.get("assisters") or []}
        try:
            row["time"] = float(row["time"])
        except (TypeError, ValueError):
            continue
        if not row["killer"] or not row["victim"]:
            continue
        row["assisters"] = [str(a) for a in row["assisters"] if a]
        rows.append(row)
    # The cumulative event feed can carry the same kill several
    # times (re-fired after a seek, under a new EventID, with the
    # time shifted by up to ~1s -- PC log 2026-12-14 showed the
    # same kill four times at 27:23/27:24).  Same killer+victim
    # within 2.5s is one scene: keep the earliest, union the
    # assisters.  The same pair fighting again later stays a
    # separate scene (respawn alone exceeds the window).
    rows.sort(key=lambda r: r["time"])
    unique = []
    for row in rows:
        match = None
        for kept in reversed(unique):
            if row["time"] - kept["time"] > 2.5:
                break
            if (_norm(kept["killer"]) == _norm(row["killer"])
                    and _norm(kept["victim"]) == _norm(row["victim"])):
                match = kept
                break
        if match is None:
            unique.append(row)
        else:
            for name in row["assisters"]:
                if _norm(name) not in {_norm(a)
                                       for a in match["assisters"]}:
                    match["assisters"].append(name)
    rows = unique

    scenes = []
    for row in rows:
        if _norm(row["killer"]) in target:
            kind = "kill"
            opponent = row["victim"]
        elif _norm(row["victim"]) in target:
            kind = "death"
            opponent = row["killer"]
        elif any(_norm(a) in target for a in row["assisters"]):
            kind = "assist"
            opponent = row["victim"]
        else:
            continue
        scenes.append({
            "event_id": row["event_id"],
            "time": row["time"],
            "kind": kind,
            "killer": row["killer"],
            "victim": row["victim"],
            "assisters": row["assisters"],
            "killer_champion": champion(row["killer"]),
            "victim_champion": champion(row["victim"]),
            "assister_champions": [champion(a) for a in row["assisters"]],
            "opponent_champion": champion(opponent),
        })
    return scenes


def plan_segments(scenes, match_length, pre=PRE_SECONDS,
                  post=POST_SECONDS):
    """Merge overlapping scene windows into filming segments."""
    segments = []
    for scene in scenes:
        start = max(0.0, scene["time"] - pre)
        end = scene["time"] + post
        if match_length:
            end = min(end, float(match_length))
        if end <= start:
            end = start + 1.0
        if segments and start <= segments[-1]["end"]:
            segments[-1]["end"] = max(segments[-1]["end"], end)
            segments[-1]["scenes"].append(scene)
        else:
            segments.append({"start": start, "end": end,
                             "scenes": [scene]})
    cursor = 0.0
    for index, segment in enumerate(segments):
        segment["index"] = index
        segment["video_start"] = cursor
        segment["duration"] = segment["end"] - segment["start"]
        cursor += segment["duration"]
        for scene in segment["scenes"]:
            scene["segment_index"] = index
            scene["video_time"] = cursor - segment["duration"] + (
                scene["time"] - segment["start"])
    return segments


def scene_label(scene):
    seconds = max(0, int(round(scene["time"])))
    kind = {"kill": "KILL", "death": "DEATH",
            "assist": "ASSIST"}[scene["kind"]]
    return (f"{seconds // 60}:{seconds % 60:02d} {kind} "
            f"{scene['opponent_champion']}")



def events_document(scenes, segments, player, match_length,
                    material_name, test_mode=False):
    totals = {"kills": 0, "deaths": 0, "assists": 0}
    for scene in scenes:
        totals[{"kill": "kills", "death": "deaths",
                "assist": "assists"}[scene["kind"]]] += 1
    return {
        "schema": SCHEMA,
        "test_mode": bool(test_mode),
        "material_video": material_name,
        "target": {
            "name": _field(player, "name"),
            "riot_id": _field(player, "riot_id"),
            "champion": _field(player, "champion"),
            "team": _field(player, "team"),
        },
        "match_length_seconds": match_length,
        "totals": totals,
        "scene_window": {"pre_seconds": PRE_SECONDS,
                         "post_seconds": POST_SECONDS},
        "segments": [
            {"index": s["index"], "match_start": s["start"],
             "match_end": s["end"], "video_start": s["video_start"],
             "duration": s["duration"]}
            for s in segments
        ],
        "scenes": [
            {**scene, "label": scene_label(scene)} for scene in scenes
        ],
        "note": ("この素材MP4とこのJSONをClaudeチャットに投げると、"
                 "映像を見て酷評台本・声・字幕付き最終動画を作ります。"),
    }


def full_events_document(scenes, segments, player, match_length,
                         material_name, *, capture_speed,
                         scan_events=None, hud=None,
                         filming_methods=None, timeline=None,
                         timeline_errors=None):
    """Events JSON for full-match material (video_time=match_time)."""
    totals = {"kills": 0, "deaths": 0, "assists": 0}
    for scene in scenes:
        totals[{"kill": "kills", "death": "deaths",
                "assist": "assists"}[scene["kind"]]] += 1
        scene["video_time"] = scene["time"]
    return {
        "schema": SCHEMA,
        "mode": "full",
        "test_mode": False,
        "material_video": material_name,
        "target": {
            "name": _field(player, "name"),
            "riot_id": _field(player, "riot_id"),
            "champion": _field(player, "champion"),
            "team": _field(player, "team"),
        },
        "match_length_seconds": match_length,
        "totals": totals,
        "capture": {
            "speed": float(capture_speed),
            "effective_fps": effective_fps(capture_speed),
            "video_time_equals_match_time": True,
            "note": ("倍速撮影後に実測尺で等速へ引き伸ばし済み。"
                     "動画時刻＝試合時刻。実効fpsは撮影速度で決まる"),
        },
        "hud": hud or dict(HUD_FIELDS),
        "filming_methods": filming_methods or [],
        "chunks": [
            {"index": s["index"], "match_start": s["start"],
             "match_end": s["end"], "video_start": s["video_start"],
             "duration": s["duration"]}
            for s in segments
        ],
        "scenes": [
            {**scene, "label": scene_label(scene)} for scene in scenes
        ],
        "scan_events": scan_events or [],
        "timeline": timeline or [],
        "timeline_note": {
            "sample_interval_game_seconds": 4,
            "contents": ("時刻ごとの全員のアイテム・レベル・"
                         "K/D/A・CS・ワードスコア・デス状態と、"
                         "activeplayerの所持ゴールド。常時"
                         "スコアボード表示の代わりに使う"),
            "unavailable": _timeline_unavailable(),
            "errors": timeline_errors or [],
        },
        "note": ("フル試合素材。動画時刻＝試合時刻。この素材MP4と"
                 "このJSONをClaudeチャットに投げると、映像を見て"
                 "フル解説（酷評＋プロアドバイス、ペン入れ・一時停止"
                 "解説込み）の最終動画を作ります。"),
    }


# ----------------------------------------------------------------------
# Own media helpers (no montage imports anywhere in this app).
# ----------------------------------------------------------------------

def _ffmpeg_candidate_dirs():
    """Folders that may hold an ffmpeg build, best first.

    PATH order alone left the app on a CPU-only ffmpeg while an
    NVENC build sat in another folder (2026-12-14), so every
    candidate is collected and the NVENC-passing one wins.
    """
    import os
    dirs = []
    if os.name == "nt":
        dirs += [r"C:\ffmpeg\bin",
                 r"C:\Program Files\ffmpeg\bin",
                 r"C:\ProgramData\chocolatey\bin"]
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            winget = Path(local) / "Microsoft" / "WinGet" / "Packages"
            try:
                dirs += [str(d) for d in sorted(
                    winget.glob("*[Ff][Ff]mpeg*/**/bin"))
                    if (d / "ffmpeg.exe").is_file()]
            except OSError:
                pass
        home = Path.home()
        dirs += [str(home / "scoop" / "shims"),
                 str(home / "ffmpeg" / "bin")]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry:
            dirs.append(entry)
    seen, out = set(), []
    for d in dirs:
        k = d.lower()
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def find_ffmpeg_tools(ffmpeg=None, ffprobe=None):
    """Locate ffmpeg/ffprobe, preferring an NVENC-passing build."""
    import os
    import shutil
    if ffmpeg and ffprobe:
        return str(ffmpeg), str(ffprobe)
    exe = ".exe" if os.name == "nt" else ""
    candidates = []
    if ffmpeg:
        candidates.append(str(ffmpeg))
    for folder in _ffmpeg_candidate_dirs():
        cand = Path(folder) / ("ffmpeg" + exe)
        if cand.is_file() and str(cand) not in candidates:
            candidates.append(str(cand))
    which = shutil.which("ffmpeg")
    if which and which not in candidates:
        candidates.append(which)
    if not candidates:
        raise RoastMaterialError(
            "ffmpeg/ffprobeが見つかりません。ffmpegをインストールして"
            "PATHを通すか、C:\\ffmpeg\\bin に置いてください")
    fallback = None
    for cand in candidates:
        sibling = Path(cand).with_name("ffprobe" + exe)
        probe = str(ffprobe) if ffprobe else (
            str(sibling) if sibling.is_file()
            else shutil.which("ffprobe"))
        if not probe:
            continue
        if fallback is None:
            fallback = (cand, probe)
        if detect_encoder_report(cand)[0] == "h264_nvenc":
            return cand, probe
    if fallback is None:
        raise RoastMaterialError(
            "ffmpegは見つかりましたがffprobeが見つかりません。"
            "同じフォルダにffprobeも置いてください："
            + "／".join(candidates))
    return fallback


def _escape_filter_path(path):
    """Escape a path for an ffmpeg filter argument (Windows-safe)."""
    text = str(path).replace("\\", "/")
    for ch in "':,[];":
        text = text.replace(ch, "\\" + ch)
    return text



_ENCODER_CACHE = {}


def _nvenc_listed(encoders_text):
    return "h264_nvenc" in (encoders_text or "")


def _nvenc_arg_variants(crf=18):
    """NVENC argument sets to try, best first.

    GTX 1070 Ti (Pascal) supports NVENC H.264; if the p5 preset
    is rejected by an older ffmpeg/driver combo, plain defaults
    usually still work, so detection tests the exact argument
    set that will be used for real encodes.
    """
    return [
        ["-c:v", "h264_nvenc", "-preset", "p5",
         "-cq", str(crf), "-b:v", "0"],
        ["-c:v", "h264_nvenc", "-preset", "p4",
         "-cq", str(crf), "-b:v", "0"],
        # Older ffmpeg/driver combos only know the named presets.
        ["-c:v", "h264_nvenc", "-preset", "fast",
         "-rc", "vbr", "-cq", str(crf), "-b:v", "0"],
        ["-c:v", "h264_nvenc", "-b:v", "8M"],
    ]


def detect_encoder_report(ffmpeg):
    """(encoder, reason) -- GPU when a real test encode passes.

    Listing alone is not proof (the driver/GPU may still reject
    it), and a silent CPU fallback left Aimin asking why the
    GPU was unused, so the reason is always reported for the
    log.  Cached per ffmpeg path.
    """
    key = str(ffmpeg)
    if key in _ENCODER_CACHE:
        return _ENCODER_CACHE[key]
    encoder, reason, chosen = "libx264", "", None
    try:
        proc = subprocess.run(
            [key, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=60)
        if not _nvenc_listed(proc.stdout):
            reason = (f"このffmpeg（{key}）にh264_nvencが"
                      "入っていません"
                      "（NVENC対応ビルドが必要です）")
        else:
            errors = []
            for args in _nvenc_arg_variants():
                # Encode to a real temp MP4 and check bytes land.
                # The old "-f null -" form produced "Nothing was
                # written into output file" for every variant on
                # the PC (GTX 1070 Ti, h264_nvenc listed), so the
                # GPU was never actually tested (2026-12-14).
                import tempfile
                fd, tmp_name = tempfile.mkstemp(suffix=".mp4")
                import os
                os.close(fd)
                try:
                    test = subprocess.run(
                        [key, "-hide_banner", "-v", "error",
                         "-nostdin", "-y", "-f", "lavfi", "-i",
                         "color=size=1280x720:rate=30",
                         "-frames:v", "30",
                         "-vf", "format=yuv420p", *args,
                         "-pix_fmt", "yuv420p", tmp_name],
                        capture_output=True, text=True, timeout=60)
                    wrote = (os.path.isfile(tmp_name)
                             and os.path.getsize(tmp_name) > 0)
                finally:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                if test.returncode == 0 and wrote:
                    encoder, chosen = "h264_nvenc", args
                    reason = ("試しエンコード成功："
                              + " ".join(args))
                    break
                tail = (test.stderr or "").strip().splitlines()
                label = " ".join(args[2:]) or "既定"
                errors.append(
                    f"[{label}] "
                    + (" / ".join(tail[-2:]) if tail else
                       f"終了コード{test.returncode}"))
            if encoder != "h264_nvenc":
                reason = (f"h264_nvencは載っていますが試し"
                          f"エンコードが全部失敗しました（{key}）："
                          + "／".join(errors))
    except Exception as exc:
        reason = f"エンコーダ判定に失敗しました：{exc}"
    _ENCODER_CACHE[key] = (encoder, reason, chosen)
    return encoder, reason, chosen


def detect_encoder(ffmpeg):
    return detect_encoder_report(ffmpeg)[0]


def encoder_args(encoder, crf=18, ffmpeg=None):
    """Video encoder arguments; NVENC (GPU) preferred for speed."""
    if encoder == "h264_nvenc":
        if ffmpeg is not None:
            _enc, _reason, chosen = detect_encoder_report(ffmpeg)
            if chosen:
                # Re-apply the requested quality to the tested set.
                args = list(chosen)
                if "-cq" in args:
                    args[args.index("-cq") + 1] = str(crf)
                return args
        return _nvenc_arg_variants(crf)[0]
    return ["-c:v", "libx264", "-preset", "veryfast",
            "-crf", str(crf)]


def encoder_label(encoder):
    return ("h264_nvenc（GPU）" if encoder == "h264_nvenc"
            else "libx264（CPU）")


def _run_ffmpeg(argv, timeout=1800):
    """Run ffmpeg; raise with the stderr tail on failure."""
    proc = subprocess.run([str(a) for a in argv],
                          capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode:
        raise RoastMaterialError(
            "ffmpegの実行に失敗しました: "
            + (proc.stderr or proc.stdout or "")[-600:])
    return proc


def probe_duration(path, ffprobe):
    proc = subprocess.run(
        [str(ffprobe), "-hide_banner", "-v", "error",
         "-show_entries", "format=duration", "-of", "csv=p=0",
         str(path)], capture_output=True, text=True, timeout=120)
    try:
        return float(proc.stdout.strip())
    except ValueError:
        raise RoastMaterialError(
            f"動画の長さを読めませんでした：{path}")




def assemble(clips, segments, output, ffmpeg, work_dir,
             runner=None, ffprobe=None, progress=lambda line: None):
    """Join filmed clips into the material MP4 (1080p60, no text).

    Own join: ffconcat demuxer (one input), no burned-in labels
    or credit (scene info is in the events JSON), silent stereo
    audio track, duration verified with ffprobe before the
    candidate replaces the output.  ffmpeg errors are logged to
    ffmpeg_assemble.log and shown, never swallowed.
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    clips = [Path(c) for c in clips]
    if not clips:
        raise RoastMaterialError("結合するクリップがありません")
    for clip in clips:
        if not clip.is_file():
            raise RoastMaterialError(f"クリップが見つかりません：{clip}")
    lst = work_dir / "roast_segments.ffconcat"
    with lst.open("w", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for clip in clips:
            name = clip.name.replace("'", "'\\''")
            f.write(f"file '{name}'\n")
    total = sum(s["duration"] for s in segments)
    base_vf = f"fps={FPS},scale=1920:1080,format=yuv420p,setsar=1"
    # GPU encode first (Aimin: 結合エンコードが長すぎる、GPU使用).
    # NVENC can be listed yet fail on the driver, so the join
    # repeats on CPU only if the GPU attempt fails.
    preferred = detect_encoder(ffmpeg)
    encoders = [preferred]
    if preferred != "libx264":
        encoders.append("libx264")
    progress(f"結合エンコーダ：{encoder_label(preferred)}"
             f"（{detect_encoder_report(ffmpeg)[1]}）")
    attempts = [(encoder_label(enc), base_vf, enc)
                for enc in encoders]
    log_path = work_dir / "ffmpeg_assemble.log"
    errors = []
    for label, vf, enc in attempts:
        candidate = work_dir / "candidate.mp4"
        if candidate.exists():
            candidate.unlink()
        argv = [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
                "-y", "-f", "concat", "-safe", "1",
                "-protocol_whitelist", "file,pipe", "-i", str(lst),
                "-f", "lavfi", "-t", f"{total:.3f}",
                "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-filter_complex", f"[0:v]{vf}[vout]",
                "-map", "[vout]", "-map", "1:a",
                *encoder_args(enc, crf=18, ffmpeg=ffmpeg),
                "-r", str(FPS), "-fps_mode", "cfr",
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", str(candidate)]
        try:
            if runner is not None:
                runner(argv)
            else:
                _run_ffmpeg(argv, timeout=1800)
            if ffprobe is not None:
                got = probe_duration(candidate, ffprobe)
                if abs(got - total) > 1.0:
                    raise RoastMaterialError(
                        f"結合結果の長さが合いません：{got:.2f}秒"
                        f"（期待 {total:.2f}秒）")
        except Exception as exc:
            errors.append(f"[{label}] {exc}")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"--- attempt {label}\nargv: {argv!r}\n"
                        f"error: {exc}\n")
            progress(f"結合（{label}）に失敗しました：{exc}")
            continue
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            output.unlink()
        candidate.replace(output)
        return output
    raise RoastMaterialError(
        "素材動画の結合に失敗しました。撮影済みクリップは残っています"
        f"（{work_dir}）。ffmpegのエラー：\n" + "\n".join(errors))


def _plan_path(work_dir):
    return Path(work_dir) / "roast_plan.json"


def write_plan(work_dir, *, material, events, segments, scenes,
               player, match_length, clips, test_mode=False,
               mode="highlight", capture_speed=1.0,
               scan_events=None, timeline=None):
    """Persist everything the join needs, before filming ends, so a
    failed join can be retried without re-filming."""
    plan = {
        "schema": SCHEMA, "test_mode": bool(test_mode),
        "material": str(material), "events": str(events),
        "match_length": match_length,
        "player": {k: _field(player, k)
                   for k in ("name", "riot_id", "champion", "team")},
        "clips": [Path(c).name for c in clips],
        "segments": segments, "scenes": scenes,
        "mode": mode, "capture_speed": float(capture_speed),
        "scan_events": scan_events or [],
        "timeline": timeline or [],
    }
    _plan_path(work_dir).write_text(
        json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    return plan


def reassemble(root, ffmpeg=None, ffprobe=None,
               progress=lambda line: None):
    """Retry only the join for an already-filmed roast folder."""
    root = Path(root)
    work = root / ".autocine" / "roast"
    if not work.is_dir():
        work = root if list(root.glob("scene-*.mp4")) else work
    ffmpeg, ffprobe = find_ffmpeg_tools(ffmpeg, ffprobe)
    plan_file = _plan_path(work)
    if plan_file.is_file():
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        clips = [work / name for name in plan["clips"]]
        segments = plan["segments"]
        material = Path(plan["material"])
        events_path = Path(plan["events"])
        assemble(clips, segments, material, ffmpeg, work,
                 ffprobe=ffprobe, progress=progress)
        if plan.get("mode") == "full":
            document = full_events_document(
                plan["scenes"], segments, plan["player"],
                plan["match_length"], material.name,
                capture_speed=plan.get("capture_speed", 1.0),
                scan_events=plan.get("scan_events"),
                timeline=plan.get("timeline"))
        else:
            document = events_document(
                plan["scenes"], segments, plan["player"],
                plan["match_length"], material.name,
                test_mode=plan.get("test_mode", False))
        events_path.write_text(
            json.dumps(document, ensure_ascii=False, indent=1),
            encoding="utf-8")
        scenes = plan["scenes"]
    else:
        clips = sorted(work.glob("scene-*.mp4"))
        if not clips:
            raise RoastMaterialError(
                f"撮影済みクリップが見つかりません：{work}")
        segments = []
        cursor = 0.0
        for i, clip in enumerate(clips):
            dur = probe_duration(clip, ffprobe)
            segments.append({"index": i, "start": cursor,
                             "end": cursor + dur, "duration": dur,
                             "video_start": cursor, "scenes": []})
            cursor += dur
        stamp = root.name.split("_roast")[0] or "roast"
        test_suffix = "_test" if "_roast_test" in root.name else ""
        material = root / f"{stamp}_roast{test_suffix}_material.mp4"
        events_path = root / f"{stamp}_roast{test_suffix}_events.json"
        assemble(clips, segments, material, ffmpeg, work,
                 ffprobe=ffprobe, progress=progress)
        document = {
            "schema": SCHEMA, "test_mode": bool(test_suffix),
            "material_video": material.name,
            "note": ("旧版で撮影済みのクリップから結合だけ再試行して"
                     "復旧した素材です。"),
            "segments": [
                {"index": s["index"], "video_start": s["video_start"],
                 "duration": s["duration"]} for s in segments],
        }
        events_path.write_text(
            json.dumps(document, ensure_ascii=False, indent=1),
            encoding="utf-8")
        scenes = []
    progress("酷評素材ができました。素材MP4とイベントJSONの2つを"
             "Museチャットに投げてください")
    return {"material": str(material), "events": str(events_path),
            "folder": str(root), "scenes": len(scenes),
            "segments": len(segments),
            "mode": plan.get("mode", "highlight") if plan_file.is_file()
                    else "highlight",
            "kills": sum(1 for s in scenes if s.get("kind") == "kill"),
            "deaths": sum(1 for s in scenes if s.get("kind") == "death"),
            "assists": sum(1 for s in scenes
                           if s.get("kind") == "assist")}


def find_retry_folder(output_dir):
    """Newest roast folder with filmed clips but no material MP4."""
    base = Path(output_dir)
    if not base.is_dir():
        return None
    candidates = []
    for root in base.glob("*_roast*"):
        work = root / ".autocine" / "roast"
        if work.is_dir() and list(work.glob("scene-*.mp4")) and \
                not list(root.glob("*_roast*_material.mp4")):
            candidates.append(root)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


# ----------------------------------------------------------------------
# Own filming procedure (independent design, Aimin 2026-12-14).
#
# Primary: realtime screen capture.  Seek to the segment start,
# wait for the seek to settle, attach the overhead (top) camera to
# the target and verify by readback, start ffmpeg window capture,
# resume playback at 1x, and stop when the replay clock reaches
# the segment end.  During normal playback the attached overhead
# camera follows the champion (that is the replay's auto camera),
# and the HUD stays visible for analysis.
#
# Fallback: game-side recording (/replay/recording).  Used when
# screen capture is unavailable/fails.  It is started WITHOUT a
# preceding seek (the recording request carries start/end itself)
# and with stall detection, so a stuck recording fails in tens of
# seconds instead of hanging for minutes; the caller then still
# has the other path.  One segment failing never kills the run:
# both paths are tried per segment, and the method used is logged.
# ----------------------------------------------------------------------

def _selection_name(player):
    return (_field(player, "selection_name") or _field(player, "name")
            or _field(player, "champion_raw")
            or _field(player, "champion") or "")


def _selection_candidates(player):
    """Ordered selectionName candidates for the camera attach.

    The tagged form ('ゆーとく#omti') was rejected by the client
    (selectionName read back empty, PC test 2026-12-14), while
    the bare game name ('ゆーとく') was accepted before.  Try
    the game name first, then the tagged/full forms, then the
    champion names as a last resort.
    """
    raw = []
    for key in ("game_name", "selection_name", "name", "riot_id"):
        value = str(_field(player, key) or "").strip()
        if value:
            raw.append(value.split("#")[0].strip())
    for key in ("selection_name", "name", "riot_id"):
        value = str(_field(player, key) or "").strip()
        if value:
            raw.append(value)
    for key in ("champion_raw", "champion"):
        value = str(_field(player, key) or "").strip()
        if value:
            raw.append(value)
    out = []
    for value in raw:
        if value and _norm(value) not in {_norm(v) for v in out}:
            out.append(value)
    return out


def _player_label(player):
    label = getattr(player, "label", None)
    if callable(label):
        try:
            return label()
        except Exception:
            pass
    return _field(player, "champion") or _field(player, "name") or "対象"


def set_auto_overhead_camera(api, player, progress=lambda line: None,
                             attempts=2, interval=0.25):
    """Attach the overhead (top) camera to the target; verify.

    cameraMode="top" + cameraAttached=True + selectionName +
    selectionOffset=0 is the replay's overhead auto-follow.
    HUD stays visible.  selectionName candidates are tried in
    order (bare game name first -- the #TAG form read back
    empty on the PC); a candidate is adopted only when the
    readback confirms it.  Every rejection is logged with the
    candidate and the readback values.
    """
    candidates = _selection_candidates(player)
    if not candidates:
        raise RoastMaterialError(
            "対象のカメラ追従名（selectionName）を決められませんでした")
    aliases = _aliases(player) | {_norm(c) for c in candidates}
    tried = []
    state = None
    for selection in candidates:
        for _attempt in range(max(1, attempts)):
            api.set_render(selectionName=selection, cameraMode="top",
                           cameraAttached=True,
                           selectionOffset={"x": 0.0, "y": 0.0,
                                            "z": 0.0},
                           interfaceAll=True,
                           healthBarChampions=True)
            if interval > 0:
                time.sleep(interval)
            state = api.render()
            if (isinstance(state, dict)
                    and state.get("cameraMode") == "top"
                    and state.get("cameraAttached") is True
                    and isinstance(state.get("selectionName"), str)
                    and _norm(state["selectionName"]) in aliases):
                progress(
                    f"オートカメラ（俯瞰）設定OK：{_player_label(player)}"
                    f"を追従（cameraMode={state.get('cameraMode')}／"
                    f"cameraAttached={state.get('cameraAttached')}／"
                    f"selectionName={state.get('selectionName')}／"
                    f"cameraPosition={state.get('cameraPosition')}）")
                return state
        tried.append(
            f"{selection}→selectionName="
            f"{state.get('selectionName') if isinstance(state, dict) else state}")
        progress(
            "オートカメラ候補が通りませんでした："
            f"selectionName={selection}／読み戻し "
            f"cameraMode={state.get('cameraMode') if isinstance(state, dict) else '-'}／"
            f"cameraAttached={state.get('cameraAttached') if isinstance(state, dict) else '-'}／"
            f"selectionName={state.get('selectionName') if isinstance(state, dict) else '-'}")
    raise RoastMaterialError(
        "オートカメラ（俯瞰）で対象を追従する状態にできませんでした"
        f"（試した候補：{'、'.join(tried)}）")

# FPS-camera attach with an overhead-style offset is the primary
# follow method.  Measured on the PC (2026-12-14): cameraMode=top
# + cameraAttached read back fine but never moved (fixed nexus),
# and the champion lock key double-tap also left cameraPosition
# fixed, while cameraMode=fps + cameraAttached + selectionName
# actually followed (movement 666 in 4s).  selectionOffset is
# added to the selection's world position (Replay API render
# semantics), so {x:0, y:1911.85, z:-1200} puts the camera at
# normal overhead height, south of the target -- the same offset
# Riot's League Director-style follow uses.  Aimin asked for a
# slightly wider view (2026-12-14: 少し引き、全体がもう少し
# 見えるように), so the offset is scaled ~1.3x to
# {x:0, y:2500, z:-1560}, keeping the same viewing angle.
# The current top-view
# cameraRotation is captured before switching and re-applied, so
# the viewing angle stays the familiar overhead one.  HUD stays
# visible (interfaceAll / healthBarChampions).
FPS_ATTACH_OFFSET = {"x": 0.0, "y": 2500.0, "z": -1560.0}


def set_fps_attach_camera(api, player, progress=lambda line: None,
                          attempts=2, interval=0.25):
    """Attach the FPS camera to the target, offset overhead.

    selectionName candidates are tried in order (bare game name
    first); a candidate is adopted only when the readback
    confirms fps + attached + matching selectionName.
    """
    candidates = _selection_candidates(player)
    if not candidates:
        raise RoastMaterialError(
            "対象のカメラ追従名（selectionName）を決められませんでした")
    aliases = _aliases(player) | {_norm(c) for c in candidates}
    # Preserve the overhead viewing angle across the mode switch.
    rotation = None
    try:
        current = api.render()
        if isinstance(current, dict):
            rot = current.get("cameraRotation")
            if isinstance(rot, dict) and all(
                    k in rot for k in ("x", "y", "z")):
                rotation = {k: float(rot[k]) for k in ("x", "y", "z")}
    except Exception:
        rotation = None
    tried = []
    state = None
    for selection in candidates:
        for _attempt in range(max(1, attempts)):
            fields = dict(
                selectionName=selection, cameraMode="fps",
                cameraAttached=True,
                selectionOffset=dict(FPS_ATTACH_OFFSET),
                interfaceAll=True, healthBarChampions=True)
            if rotation is not None:
                fields["cameraRotation"] = dict(rotation)
            api.set_render(**fields)
            if interval > 0:
                time.sleep(interval)
            state = api.render()
            if (isinstance(state, dict)
                    and state.get("cameraMode") == "fps"
                    and state.get("cameraAttached") is True
                    and isinstance(state.get("selectionName"), str)
                    and _norm(state["selectionName"]) in aliases):
                progress(
                    f"FPSアタッチカメラ設定OK：{_player_label(player)}"
                    f"を追従（cameraMode=fps／cameraAttached=True／"
                    f"selectionName={state.get('selectionName')}／"
                    f"selectionOffset={FPS_ATTACH_OFFSET}／"
                    f"cameraRotation={rotation}／"
                    f"cameraPosition={state.get('cameraPosition')}）")
                return state
        tried.append(
            f"{selection}→selectionName="
            f"{state.get('selectionName') if isinstance(state, dict) else state}")
        progress(
            "FPSアタッチ候補が通りませんでした："
            f"selectionName={selection}／読み戻し "
            f"cameraMode={state.get('cameraMode') if isinstance(state, dict) else '-'}／"
            f"cameraAttached={state.get('cameraAttached') if isinstance(state, dict) else '-'}／"
            f"selectionName={state.get('selectionName') if isinstance(state, dict) else '-'}")
    raise RoastMaterialError(
        "FPSアタッチで対象を追従する状態にできませんでした"
        f"（試した候補：{'、'.join(tried)}）")


def _camera_position(state):
    pos = (state or {}).get("cameraPosition") or {}
    try:
        return (float(pos.get("x") or 0), float(pos.get("y") or 0),
                float(pos.get("z") or 0))
    except (TypeError, ValueError):
        return (0.0, 0.0, 0.0)


def _xz_distance(a, b):
    return ((a[0] - b[0]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def _trajectory_at(points, t):
    if t <= points[0][0]:
        return points[0][1]
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if t <= t1:
            ratio = 0.0 if t1 <= t0 else (t - t0) / (t1 - t0)
            return tuple(p0[i] + (p1[i] - p0[i]) * ratio
                         for i in range(3))
    return points[-1][1]


def _sample_camera(api, seconds, stop=None, interval=0.25):
    """cameraPosition samples while playback runs."""
    samples = []
    deadline = time.monotonic() + seconds
    while True:
        if stop is not None and stop.is_set():
            raise RoastMaterialError("CANCELLED_NO_RETRY")
        state = api.render()
        pb = api.playback()
        samples.append((float(pb.get("time") or 0),
                        _camera_position(state)))
        if time.monotonic() >= deadline:
            return samples
        time.sleep(interval)


def _movement(samples):
    if len(samples) < 2:
        return 0.0
    first = samples[0][1]
    return max(_xz_distance(first, pos) for _t, pos in samples)


# Replay camera lock keys (Riot replay FAQ): blue team (ORDER)
# is 1-5, red team (CHAOS) is Q/W/E/R/T, in scoreboard order;
# pressing the same key twice locks the camera onto that
# champion ("キャラ固定").  The Replay API's cameraAttached is
# an FPS-camera feature: with cameraMode=top it read back fine
# on the PC yet the camera never moved (fixed nexus footage,
# 2026-12-14), so the lock key is the way to keep the overhead
# camera on the target.
BLUE_LOCK_KEYS = "12345"
RED_LOCK_KEYS = "QWERT"
_VK = {**{c: 0x31 + i for i, c in enumerate(BLUE_LOCK_KEYS)},
       "Q": 0x51, "W": 0x57, "E": 0x45, "R": 0x52, "T": 0x54}
GAME_WINDOW_TITLE = "League of Legends (TM) Client"


def lock_key_for(player, players):
    """Camera-lock key for the target, from team + roster order."""
    team = str(_field(player, "team") or "").upper()
    keys = {"ORDER": BLUE_LOCK_KEYS, "BLUE": BLUE_LOCK_KEYS,
            "CHAOS": RED_LOCK_KEYS, "RED": RED_LOCK_KEYS}.get(team)
    if keys is None:
        raise RoastMaterialError(
            f"対象のチームが分からないため固定キーを決められません"
            f"（team={team or '不明'}）")
    aliases = _aliases(player)
    teammates = [q for q in (players or [])
                 if str(_field(q, "team") or "").upper()
                 in (team, "BLUE" if team == "ORDER" else
                     "RED" if team == "CHAOS" else team)]
    for index, mate in enumerate(teammates):
        if mate is player or (_aliases(mate) & aliases):
            if index >= len(keys):
                break
            return keys[index]
    raise RoastMaterialError(
        "対象がプレイヤー一覧で見つからないため固定キーを"
        "決められませんでした")


def send_lock_key(key, progress=lambda line: None):
    """Bring the game window forward and double-tap the lock key.

    Windows only (ctypes user32).  Raises with a clear message
    when the window cannot be found/foregrounded, so filming
    never silently proceeds with an unlocked camera.
    """
    import os
    if os.name != "nt":
        raise RoastMaterialError(
            "カメラ固定キー送信はWindowsでのみ使えます")
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, GAME_WINDOW_TITLE)
    if not hwnd:
        raise RoastMaterialError(
            f"LoLのゲームウィンドウ（{GAME_WINDOW_TITLE}）が"
            "見つかりません。リプレイ画面を開いたままにしてください")
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.4)
    if user32.GetForegroundWindow() != hwnd:
        # One retry after a click-free nudge: foreground rules
        # can refuse the first call when another app has focus.
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.4)
    foreground_ok = user32.GetForegroundWindow() == hwnd
    progress(f"固定キー送信前の前面化："
             f"{'OK' if foreground_ok else 'NG（前面化できませんでした）'}")
    vk = _VK[key]
    for _ in range(2):
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.05)
        user32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP
        time.sleep(0.18)
    progress(f"カメラ固定キーを送信しました：{key}×2")
    time.sleep(0.3)


def apply_camera_lock(api, player, players, progress,
                      key_sender=None):
    """Lock the overhead camera onto the target via the lock key.

    HUD settings go through the API; the lock itself is the
    in-replay double-tap.  cameraAttached is deliberately NOT
    set: it is the FPS-camera attach and does not follow in
    top view (proven on the PC).
    """
    key = lock_key_for(player, players)
    api.set_render(cameraMode="top", interfaceAll=True,
                   healthBarChampions=True)
    (key_sender or send_lock_key)(key, progress)
    return key


def probe_camera_follow(api, player, segment, progress, stop=None,
                        players=None, key_sender=None):
    """Prove the camera follows before filming anything.

    Primary: FPS-camera attach with overhead offset -- the only
    method measured moving on the PC (movement 666 in 4s,
    2026-12-14).  Fallbacks, each measured the same way: champion
    lock key double-tap, then overhead API attach (both measured
    fixed on the PC, kept only as measured fallbacks).  Nothing
    moving = explicit error; fixed-camera material is never
    produced.
    """
    start = float(segment["start"])

    def measure(label):
        api.set_playback(paused=False, speed=1.0)
        pb = api.playback()
        progress(f"プローブ再生状態：paused={pb.get('paused')}／"
                 f"time={pb.get('time')}")
        samples = _sample_camera(api, 4.0, stop=stop)
        api.set_playback(paused=True, speed=1.0)
        moved = _movement(samples)
        snapped = max((_xz_distance(baseline, pos)
                       for _t, pos in samples), default=0.0)
        progress(f"カメラ追従プローブ（{label}）：移動量{moved:.0f}／"
                 f"初期位置からのずれ{snapped:.0f}／"
                 f"位置{samples[-1][1] if samples else baseline}")
        return moved, snapped

    api.set_playback(time=start, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    baseline = _camera_position(api.render())
    # 1. FPS attach + overhead offset (measured moving on PC).
    try:
        set_fps_attach_camera(api, player, progress)
        moved, snapped = measure("FPSアタッチ")
        if moved > 80.0 or snapped > 600.0:
            progress("カメラ追従を確認しました（FPSアタッチ方式）")
            return "fps_attach"
        progress("FPSアタッチでもカメラが動きませんでした。"
                 "固定キーも試します")
    except RoastMaterialError as exc:
        if str(exc) == "CANCELLED_NO_RETRY":
            raise
        progress(f"FPSアタッチが使えませんでした：{exc}")
    # 2. Manual lock preservation: if Aimin double-clicked the
    #    portrait / double-tapped the key in the replay himself,
    #    do not touch the camera at all -- just seek, play and
    #    measure.  This also answers whether seeking breaks a
    #    manual lock (movement after the seek = lock survived).
    api.set_playback(time=start, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    api.set_render(interfaceAll=True, healthBarChampions=True)
    moved, snapped = measure("手動固定の保持（カメラ未操作）")
    if moved > 80.0 or snapped > 600.0:
        progress("カメラ追従を確認しました"
                 "（手動固定を壊さない方式）")
        return "manual"
    progress("手動固定も保持されていませんでした。"
             "固定キー送信も試します")
    # 3. Champion lock key (auxiliary; measured fixed on PC).
    api.set_playback(time=start, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    try:
        key = apply_camera_lock(api, player, players, progress,
                                key_sender=key_sender)
    except Exception as exc:
        progress(f"カメラ固定キーが使えませんでした：{exc}")
        key = None
    if key is not None:
        moved, snapped = measure(f"固定キー{key}×2")
        if moved > 80.0 or snapped > 600.0:
            progress("カメラ追従を確認しました（キャラ固定方式）")
            return "lock"
        progress("固定キーでもカメラが動きませんでした。"
                 "俯瞰アタッチも試します")
    # 4. Overhead API attach (measured, never trusted blindly).
    api.set_playback(time=start, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    set_auto_overhead_camera(api, player, progress)
    moved, snapped = measure("俯瞰アタッチ")
    if moved > 80.0 or snapped > 600.0:
        progress("カメラ追従を確認しました（俯瞰アタッチ方式）")
        return "attach"
    raise RoastMaterialError(
        "カメラが対象を追従しませんでした（FPSアタッチ・手動固定・固定キー・"
        f"俯瞰アタッチともcameraPositionが固定：{baseline}）。"
        "固定カメラの素材を作らないため撮影を中止しました。"
        "リプレイ画面で対象のポートレートをダブルクリックして"
        "カメラが固定されるか確認してください")


def clip_mean_luma(path, ffmpeg):
    """Mean brightness (0-255) of sampled frames; None if unreadable.

    Window capture of the GPU-rendered game came back pure
    black on the PC while every log line said success, so each
    filmed clip is measured before it is accepted.
    """
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
             "-i", str(path), "-vf",
             "fps=1,scale=64:36,format=gray",
             "-frames:v", "8", "-f", "rawvideo", "-"],
            capture_output=True, timeout=120)
        data = proc.stdout or b""
        if not data:
            return None
        return sum(data) / len(data)
    except Exception:
        return None


BLACK_LUMA_THRESHOLD = 10.0


def verify_clip_not_black(path, ffmpeg, progress):
    luma = clip_mean_luma(path, ffmpeg)
    progress(f"クリップ輝度チェック：平均{luma if luma is None else round(luma, 1)}"
             f"（{Path(path).name}）")
    if luma is not None and luma < BLACK_LUMA_THRESHOLD:
        raise RoastMaterialError(
            f"撮影映像が真っ黒でした（平均輝度{luma:.1f}）")
    return luma


def _wait_seek_settled(api, stop=None, timeout=20.0):
    from .replay_api import _wait_seek_settled as wait
    return wait(api, stop=stop, timeout=timeout)


def game_window_client_rect(user32=None):
    """Client-area rect (x, y, w, h) of the LoL game window.

    Windows only.  The window is brought to the front first so
    a region capture of the desktop shows the game, not
    whatever overlaps it.  Raises when the window is missing
    or minimized/tiny, so capture never silently widens to
    the whole desktop (Aimin 2026-12-14: 全画面録画している).
    """
    import ctypes
    import os
    if user32 is None:
        if os.name != "nt":
            raise RoastMaterialError(
                "画面キャプチャ撮影はWindowsでのみ使えます")
        user32 = ctypes.windll.user32
        try:
            # Physical pixels, matching gdigrab offsets, even
            # when Windows display scaling is not 100%.
            user32.SetProcessDPIAware()
        except Exception:
            pass
    hwnd = user32.FindWindowW(None, GAME_WINDOW_TITLE)
    if not hwnd:
        raise RoastMaterialError(
            f"LoLのゲームウィンドウ（{GAME_WINDOW_TITLE}）が"
            "見つかりません。リプレイ画面を開いたままにしてください")
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    rect = RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        raise RoastMaterialError(
            "LoLウィンドウの領域を取得できませんでした")
    origin = POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise RoastMaterialError(
            "LoLウィンドウの位置を取得できませんでした")
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    # Even dimensions for yuv420p encoders.
    width -= width % 2
    height -= height % 2
    if width < 320 or height < 240:
        raise RoastMaterialError(
            f"LoLウィンドウが小さすぎます（{width}x{height}）。"
            "リプレイ画面を大きく表示してください")
    return int(origin.x), int(origin.y), width, height


def _capture_argv(ffmpeg, source, raw_path, encoder="libx264",
                  region=None):
    # NOTE: no -nostdin here.  Capture is stopped by sending
    # "q" on stdin; with -nostdin ffmpeg ignores it, the wait
    # times out, the process is killed and the MP4 has no moov
    # atom (every scene failed that way on the PC, 2026-12-14,
    # wasting ~15s per scene and falling back to fixed-camera
    # game-side recording).  Raw capture goes to Matroska,
    # which stays readable even if the stop is rough.
    region_args = []
    if region is not None:
        x, y, width, height = region
        # gdigrab region capture: only the LoL client area of
        # the desktop, never the whole screen.
        region_args = ["-offset_x", str(int(x)),
                       "-offset_y", str(int(y)),
                       "-video_size", f"{int(width)}x{int(height)}"]
    return [str(ffmpeg), "-hide_banner", "-v", "error",
            "-y", "-f", "gdigrab", "-framerate", str(FPS),
            "-draw_mouse", "0", *region_args, "-i", source,
            "-vf", f"fps={FPS},scale=1920:1080:flags=lanczos,"
                   "format=yuv420p,setsar=1",
            *encoder_args(encoder, crf=16, ffmpeg=ffmpeg),
            "-r", str(FPS), str(raw_path)]


def capture_segment_realtime(api, player, segment, clip_path, ffmpeg,
                             progress, stop=None,
                             popen=subprocess.Popen, mode="fps_attach",
                             on_fraction=None, players=None,
                             key_sender=None, speed=1.0,
                             on_poll=None):
    """Film one segment by realtime capture (fallback path).

    ``mode`` comes from probe_camera_follow(): "lock" re-applies
    the champion lock key before the take; "attach" uses the
    overhead API attach.  Only the LoL window is captured:
    gdigrab region capture of the game client area first
    (title capture of the GPU-rendered game window came back
    pure black on the PC), title capture second.  The whole
    desktop is never captured (Aimin 2026-12-14).  Camera
    movement during the take is measured and logged either way.
    """
    import os
    if os.name != "nt" and popen is subprocess.Popen:
        raise RoastMaterialError(
            "画面キャプチャ撮影はWindowsでのみ使えます")
    start, end = float(segment["start"]), float(segment["end"])
    duration = end - start
    clip_path = Path(clip_path)
    raw_path = clip_path.with_name(clip_path.stem + "-capture.mkv")
    # 1. Seek while paused and WAIT for the seek to settle.
    #    (Starting anything mid-seek is the prime suspect for the
    #    previous recording hang.)
    api.set_playback(time=start, paused=True, speed=1.0)
    pb = _wait_seek_settled(api, stop=stop)
    progress(f"再生位置 {float(pb.get('time') or 0):.1f}秒"
             f"（場面開始 {start:.1f}秒）・一時停止・1倍速")
    # 2. Camera: champion lock key (キャラ固定), or overhead
    #    API attach when the probe proved that follows.
    if mode == "fps_attach":
        set_fps_attach_camera(api, player, progress)
    elif mode == "manual":
        # Preserve Aimin's manual camera lock: HUD only.
        api.set_render(interfaceAll=True,
                       healthBarChampions=True)
        progress("手動固定を保持して撮影します（カメラ未操作）")
    elif mode == "lock":
        apply_camera_lock(api, player, players, progress,
                          key_sender=key_sender)
    else:
        set_auto_overhead_camera(api, player, progress)
    # 3. Start capture of the LoL window only (client-area
    #    region first, title capture second; never the whole
    #    desktop).  GPU encode when available: CPU x264 at
    #    1080p60 competes with the game itself.
    encoder = detect_encoder(ffmpeg)
    sources = []
    try:
        rect = game_window_client_rect()
        sources.append((
            f"LoLウィンドウ領域 {rect[2]}x{rect[3]}"
            f"（位置 {rect[0]},{rect[1]}）",
            "desktop", rect))
    except Exception as exc:
        progress(f"LoLウィンドウ領域を取得できませんでした：{exc}"
                 "。タイトル指定キャプチャを試します")
    sources.append((f"title={GAME_WINDOW_TITLE}",
                    f"title={GAME_WINDOW_TITLE}", None))
    proc = None
    last_error = ""
    capture_started = None
    for label, source, region in sources:
        if raw_path.exists():
            raw_path.unlink()
        capture_started = time.monotonic()
        proc = popen(
            _capture_argv(ffmpeg, source, raw_path, encoder,
                          region=region),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        time.sleep(0.8)
        if proc.poll() is None:
            progress(f"画面キャプチャ開始（{label}）")
            break
        last_error = ""
        try:
            last_error = (proc.stderr.read() or b"").decode(
                "utf-8", "replace")[-300:]
        except Exception:
            pass
        proc = None
        progress(f"画面キャプチャ開始失敗（{label}）：{last_error}")
    if proc is None:
        raise RoastMaterialError(
            f"画面キャプチャを開始できませんでした：{last_error}")
    # 4. Resume playback; capture runs in realtime with it.
    #    Pre-roll is measured directly (capture start -> playback
    #    resume), never derived from total elapsed time: the old
    #    derivation absorbed the 15s ffmpeg-stop timeout and
    #    trimmed 15s of real footage.
    api.set_playback(paused=False, speed=float(speed))
    preroll = max(0.0, time.monotonic() - capture_started)
    progress(f"録画開始：{start:.1f}秒から{end:.1f}秒まで"
             f"（試合{duration:.1f}秒を{float(speed):g}倍速、"
             f"エンコーダ{encoder_label(encoder)}）")
    deadline = time.monotonic() + duration / float(speed) + 30.0
    camera_samples = []
    try:
        while True:
            if stop is not None and stop.is_set():
                raise RoastMaterialError("CANCELLED_NO_RETRY")
            if proc.poll() is not None:
                raise RoastMaterialError(
                    "画面キャプチャが途中で終了しました")
            pb = api.playback()
            t = float(pb.get("time") or 0)
            if on_poll is not None:
                # Simultaneous scan: collect events/timeline
                # during this same playback (Aimin 2026-12-14).
                on_poll(t)
            camera_samples.append((t, _camera_position(api.render())))
            if on_fraction is not None and duration > 0:
                on_fraction(min(1.0, max(0.0, (t - start) / duration)))
            if t >= end - 0.05:
                break
            if time.monotonic() > deadline:
                raise RoastMaterialError(
                    "撮影が終わりませんでした"
                    f"（再生位置 {t:.1f}/{end:.1f}秒）")
            time.sleep(0.2)
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass
        # Stop ffmpeg cleanly with "q" (stdin is open: the argv
        # deliberately has no -nostdin).
        try:
            if proc.poll() is None:
                proc.stdin.write(b"q")
                proc.stdin.flush()
                proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    moved = _movement(camera_samples)
    progress(f"撮影中カメラ移動量：{moved:.0f}（方式：{mode}）")
    if not raw_path.is_file() or raw_path.stat().st_size == 0:
        raise RoastMaterialError("画面キャプチャの映像が残りませんでした")
    # 5. Trim only the measured pre-roll and normalize to exactly
    #    the segment duration.  GPU encode when available.
    progress(f"録画完了：頭{preroll:.1f}秒を切って{clip_path.name}へ")
    # Captured wall duration is preroll + duration/speed; trim
    # the preroll, then stretch by speed back to match duration.
    stretch = (f"setpts=PTS*{float(speed):.6f},"
               if abs(float(speed) - 1.0) >= 0.02 else "")
    _run_ffmpeg(
        [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin", "-y",
         "-ss", f"{preroll:.3f}", "-i", str(raw_path),
         "-t", f"{duration:.3f}",
         "-vf", stretch + f"fps={FPS},scale=1920:1080,"
                           "format=yuv420p,setsar=1",
         *encoder_args(encoder, crf=16, ffmpeg=ffmpeg),
         "-r", str(FPS), "-an", str(clip_path)], timeout=900)
    try:
        raw_path.unlink()
    except OSError:
        pass
    return clip_path


def record_segment_game_side(api, player, segment, clip_path,
                             ffmpeg, ffprobe, progress, stop=None,
                             players=None, key_sender=None,
                             mode="fps_attach", speed=1.0,
                             on_poll=None):
    """Film one segment with /replay/recording (primary).

    The game renders this itself, so it cannot come back black
    the way window capture did.  Seek to the segment start,
    wait for the seek to settle, apply the champion lock key
    (キャラ固定), then start the recording request.  Completion
    from the client recording flag + file growth, with stall
    detection so a stuck recording fails fast.
    """
    start, end = float(segment["start"]), float(segment["end"])
    duration = end - start
    clip_path = Path(clip_path)
    webm = clip_path.with_name(clip_path.stem + "-game.webm")
    if webm.exists():
        webm.unlink()
    api.set_playback(time=start, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    if mode == "fps_attach":
        set_fps_attach_camera(api, player, progress)
    elif mode == "manual":
        # Preserve Aimin's manual camera lock: HUD only.
        api.set_render(interfaceAll=True,
                       healthBarChampions=True)
        progress("手動固定を保持して撮影します（カメラ未操作）")
    elif mode == "lock":
        apply_camera_lock(api, player, players, progress,
                          key_sender=key_sender)
    else:
        set_auto_overhead_camera(api, player, progress)
    request = {
        "recording": True,
        "path": str(webm),
        "codec": "webm",
        "startTime": start,
        "endTime": end,
        "enforceFrameRate": True,
        "framesPerSecond": FPS,
        "replaySpeed": float(speed),
    }
    progress(f"ゲーム側録画開始：{start:.1f}秒から{end:.1f}秒"
             f"（試合{duration:.1f}秒、replaySpeed={float(speed):g}）")
    api.set_recording(request)
    started = time.monotonic()
    hard_deadline = started + max(
        90.0, duration / float(speed) * 6.0 + 45.0)
    last_size = -1
    last_growth = started
    seen_recording = False
    stable_polls = 0
    camera_samples = []
    try:
        while True:
            if stop is not None and stop.is_set():
                raise RoastMaterialError("CANCELLED_NO_RETRY")
            now = time.monotonic()
            camera_samples.append(
                (now, _camera_position(api.render())))
            if on_poll is not None:
                # Simultaneous scan while the game records:
                # poll events/timeline in this same pass, so
                # no separate scan playback is needed.
                on_poll(None)
            state = api.recording_state()
            recording = state.get("recording")
            if recording is True:
                seen_recording = True
            try:
                size = webm.stat().st_size
            except OSError:
                size = -1
            if size > last_size:
                last_size = size
                last_growth = now
                stable_polls = 0
            elif size > 0:
                stable_polls += 1
            elapsed = now - started
            # Finished: client says idle and a file is present.
            if size > 0 and recording is False and (
                    seen_recording or elapsed >= 3.0) and \
                    stable_polls >= 2:
                break
            # Never started: no flag, no file growth -> fail fast.
            if not seen_recording and size <= 0 and elapsed > 20.0:
                raise RoastMaterialError(
                    "ゲーム側録画が開始しませんでした"
                    "（20秒待っても録画状態・ファイルなし）")
            # Stalled: started but nothing grows for a while.
            if seen_recording and now - last_growth > 30.0 and \
                    recording is not False:
                raise RoastMaterialError(
                    "ゲーム側録画が止まりました"
                    f"（{elapsed:.0f}秒経過、ファイル{max(last_size, 0)}"
                    "バイトで増加なし）")
            if now > hard_deadline:
                raise RoastMaterialError(
                    f"ゲーム側録画が{hard_deadline - started:.0f}秒"
                    "以内に終わりませんでした")
            time.sleep(0.5)
    finally:
        try:
            api.set_recording({"recording": False})
        except Exception:
            pass
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass
    if not webm.is_file() or webm.stat().st_size == 0:
        raise RoastMaterialError("ゲーム側録画のファイルが残りませんでした")
    moved = _movement(camera_samples)
    progress(f"ゲーム側録画中カメラ移動量：{moved:.0f}")
    if moved < 30.0:
        raise RoastMaterialError(
            "ゲーム側録画のカメラが固定されていました"
            f"（移動量{moved:.0f}）。固定カメラ素材は破棄します")
    got = probe_duration(webm, ffprobe)
    progress(f"ゲーム側録画完了：実測{got:.1f}秒"
             f"（試合{duration:.1f}秒／撮影{float(speed):g}倍速）、"
             "等速へ引き伸ばしてMP4へ変換します")
    # Normalize by measured duration: speed filming yields
    # got ~= duration/speed, stretched frame-stepped timestamps
    # yield got >> duration; both are corrected by the ratio.
    vf = normalize_vf(got, duration)
    _run_ffmpeg(
        [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin", "-y",
         "-i", str(webm), "-t", f"{duration:.3f}", "-vf", vf,
         *encoder_args(detect_encoder(ffmpeg), crf=16, ffmpeg=ffmpeg),
         "-r", str(FPS), "-an", str(clip_path)], timeout=900)
    return clip_path


def film_segment(api, player, segment, clip_path, ffmpeg, ffprobe,
                 progress, stop=None, mode="fps_attach",
                 on_fraction=None, players=None, key_sender=None,
                 speed=1.0, on_poll=None):
    """Film one segment; log which path was used.

    Game-side recording first (the game renders it, with the
    champion lock key applied, so no black frames and the
    overhead camera stays on the target), realtime LoL-window
    capture as fallback.  Every accepted clip must pass the
    brightness check and the camera-movement check inside its
    path; black or fixed-camera footage is discarded and the
    next method is tried.  Nothing is called "done" blind.
    """
    errors = []
    attempts = [
        ("ゲーム側録画", lambda: record_segment_game_side(
            api, player, segment, clip_path, ffmpeg, ffprobe,
            progress, stop=stop, players=players,
            key_sender=key_sender, mode=mode, speed=speed,
            on_poll=on_poll)),
        ("画面キャプチャ", lambda: capture_segment_realtime(
            api, player, segment, clip_path, ffmpeg, progress,
            stop=stop, mode=mode, on_fraction=on_fraction,
            players=players, key_sender=key_sender, speed=speed,
            on_poll=on_poll)),
    ]
    for label, fn in attempts:
        try:
            fn()
            verify_clip_not_black(clip_path, ffmpeg, progress)
            progress(f"場面撮影完了（{label}）：{Path(clip_path).name}")
            return label
        except Exception as exc:
            if str(exc) == "CANCELLED_NO_RETRY" or (
                    stop is not None and stop.is_set()):
                raise RoastMaterialError("停止しました")
            errors.append(f"{label}：{exc}")
            progress(f"{label}で撮影できませんでした：{exc}"
                     "。次の方法で撮影します")
            try:
                Path(clip_path).unlink()
            except OSError:
                pass
    raise RoastMaterialError(
        "場面を撮影できませんでした（" + "／".join(errors) + "）")


def produce_material(api, player, players, scan_result, output_dir,
                     *, progress=lambda line: None, stop=None,
                     recorder=None, ffmpeg=None, ffprobe=None,
                     now=None, progress_percent=None, test_mode=False):
    """Film all kill/death/assist scenes and export MP4 + JSON.

    ``recorder(api, player, segment, clip_path, progress, stop)``
    is a test seam writing the segment MP4; the default is
    film_segment (own realtime capture + game-side fallback).
    """
    if player is None:
        raise RoastMaterialError("対象を選んでください")
    if scan_result is None or not getattr(scan_result, "complete", False):
        raise RoastMaterialError(
            "先にスキャンしてください（キル一覧が出ている状態で押してください）")
    scenes = extract_scenes(scan_result.events, player, players)
    if not scenes:
        raise RoastMaterialError(
            "対象のキル／デス／アシスト場面がありませんでした")
    match_length = float(scan_result.length)
    segments = plan_segments(scenes, match_length)
    if test_mode:
        # Test material: film only the first segment so camera
        # lock / framing can be checked quickly (Aimin 2026-12-14).
        segments = segments[:1]
        scenes = list(segments[0]["scenes"])
    kills = sum(1 for s in scenes if s["kind"] == "kill")
    deaths = sum(1 for s in scenes if s["kind"] == "death")
    assists = sum(1 for s in scenes if s["kind"] == "assist")
    if test_mode:
        progress("テストモード：最初の1場面だけ撮影します"
                 "（カメラ固定の確認用）")
    progress(f"酷評素材：{kills}キル{deaths}デス{assists}アシスト、"
             f"{len(segments)}場面を撮影します")

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    champion = re.sub(r"[^\w\-]+", "_",
                      _field(player, "champion_raw")
                      or _field(player, "champion") or "target")
    test_suffix = "_test" if test_mode else ""
    root = Path(output_dir) / f"{stamp}_{champion}_roast{test_suffix}"
    suffix = 1
    while root.exists():
        suffix += 1
        root = (Path(output_dir)
                / f"{stamp}_{champion}_roast{test_suffix}-{suffix}")
    work = root / ".autocine" / "roast"
    work.mkdir(parents=True)
    material = root / f"{stamp}_{champion}_roast{test_suffix}_material.mp4"
    events_path = root / f"{stamp}_{champion}_roast{test_suffix}_events.json"
    ffmpeg, ffprobe = find_ffmpeg_tools(ffmpeg, ffprobe)

    clips = []
    methods = []
    total_duration = sum(s["duration"] for s in segments) or 1.0
    filmed_duration = 0.0

    def report_percent(fraction_of_filming):
        # Filming is 10-90% of the whole job; join is 90-100%.
        if progress_percent is not None:
            progress_percent(10.0 + 80.0 * fraction_of_filming)

    try:
        # Prepare: paused at 1x, then PROVE the camera follows
        # before filming anything (fixed-nexus footage must
        # never be produced again).
        api.set_playback(paused=True, speed=1.0)
        _enc, _reason, _chosen = detect_encoder_report(ffmpeg)
        progress(f"エンコーダ判定：{encoder_label(_enc)}"
                 f"（{_reason}）")
        if recorder is not None:
            mode = "fps_attach"
        else:
            mode = probe_camera_follow(api, player, segments[0],
                                       progress, stop=stop,
                                       players=players)
        apply_hud(api, progress)
        report_percent(0.0)
        for segment in segments:
            if stop is not None and stop.is_set():
                raise RoastMaterialError("停止しました")
            index = segment["index"]
            labels = " / ".join(scene_label(s)
                                 for s in segment["scenes"])
            progress(f"撮影中 {index + 1}/{len(segments)}：{labels}")
            clip = work / f"scene-{index:03d}.mp4"
            if recorder is not None:
                recorder(api, player, segment, clip, progress, stop)
                methods.append("test")
            else:
                base = filmed_duration

                def on_fraction(frac, base=base, segment=segment):
                    report_percent(
                        (base + frac * segment["duration"])
                        / total_duration)

                methods.append(film_segment(
                    api, player, segment, clip, ffmpeg, ffprobe,
                    progress, stop=stop, mode=mode,
                    on_fraction=on_fraction, players=players))
            filmed_duration += segment["duration"]
            report_percent(filmed_duration / total_duration)
            if not clip.is_file() or clip.stat().st_size == 0:
                raise RoastMaterialError(
                    f"場面{index + 1}のクリップが残りませんでした")
            clips.append(clip)
            # Persist the plan after every segment so even a later
            # failure leaves a join-retryable folder.
            write_plan(work, material=material, events=events_path,
                       segments=segments, scenes=scenes,
                       player=player, match_length=match_length,
                       clips=clips, test_mode=test_mode)
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass

    progress("素材動画を結合しています…")
    if progress_percent is not None:
        progress_percent(90.0)
    assemble(clips, segments, material, ffmpeg, work,
             ffprobe=ffprobe, progress=progress)
    verify_clip_not_black(material, ffmpeg, progress)
    if progress_percent is not None:
        progress_percent(100.0)
    document = events_document(scenes, segments, player, match_length,
                               material.name, test_mode=test_mode)
    document["filming_methods"] = methods
    events_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=1),
        encoding="utf-8")
    progress("酷評素材ができました。素材MP4とイベントJSONの2つを"
             "Museチャットに投げてください")
    return {"material": str(material), "events": str(events_path),
            "folder": str(root), "scenes": len(scenes),
            "segments": len(segments), "test_mode": bool(test_mode),
            "kills": kills, "deaths": deaths, "assists": assists}


def produce_full_material(api, player, players, scan_result,
                          output_dir, *, progress=lambda line: None,
                          stop=None, recorder=None, ffmpeg=None,
                          ffprobe=None, now=None,
                          progress_percent=None,
                          capture_speed=DEFAULT_CAPTURE_SPEED,
                          chunk_seconds=FULL_CHUNK_SECONDS):
    """Film the whole match for full commentary; MP4 + JSON.

    Single pass (Aimin 2026-12-14): when ``scan_result`` is
    None, events + timeline are collected *while* filming --
    the filming loop polls the live-client feed during the
    same playback that records, so the replay is played once,
    not scanned first and filmed second.  The selected player
    is camera-locked before filming starts and followed for
    the whole match.  A completed ``scan_result`` may still
    be passed (already-scanned path).  Chunks are stretched
    back to match duration, so video_time == match_time.
    """
    if player is None:
        raise RoastMaterialError("対象を選んでください")
    speed = float(capture_speed)
    if speed not in CAPTURE_SPEEDS:
        raise RoastMaterialError(
            f"撮影速度は{CAPTURE_SPEEDS}のどれかにしてください：{speed}")
    single_pass = not (
        scan_result is not None
        and getattr(scan_result, "complete", False))
    if single_pass:
        try:
            match_length = float(api.playback().get("length") or 0)
        except Exception as exc:
            raise RoastMaterialError(
                "リプレイの長さを取得できませんでした。"
                f"リプレイが開いているか確認してください：{exc}"
            ) from exc
        if match_length <= 0:
            raise RoastMaterialError(
                "リプレイの長さを取得できませんでした。"
                "リプレイが開いているか確認してください")
        scenes = []
    else:
        scenes = extract_scenes(scan_result.events, player, players)
        match_length = float(scan_result.length)
    segments = plan_full_chunks(match_length, chunk_seconds)
    kills = sum(1 for s in scenes if s["kind"] == "kill")
    deaths = sum(1 for s in scenes if s["kind"] == "death")
    assists = sum(1 for s in scenes if s["kind"] == "assist")
    progress(
        f"フル解説素材：試合{match_length / 60:.1f}分を"
        f"{len(segments)}分割、{speed:g}倍速で撮影します"
        f"（実効{effective_fps(speed):g}fps、出力は等速に"
        f"引き伸ばし、動画時刻＝試合時刻）"
        + ("／スキャンと録画を同時に行います（一度だけ再生）"
           if single_pass else
           f"／{kills}キル{deaths}デス{assists}アシスト"))

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    champion = re.sub(r"[^\w\-]+", "_",
                      _field(player, "champion_raw")
                      or _field(player, "champion") or "target")
    root = Path(output_dir) / f"{stamp}_{champion}_roast_full"
    suffix = 1
    while root.exists():
        suffix += 1
        root = (Path(output_dir)
                / f"{stamp}_{champion}_roast_full-{suffix}")
    work = root / ".autocine" / "roast"
    work.mkdir(parents=True)
    material = root / f"{stamp}_{champion}_roast_full_material.mp4"
    events_path = root / f"{stamp}_{champion}_roast_full_events.json"
    ffmpeg, ffprobe = find_ffmpeg_tools(ffmpeg, ffprobe)

    clips = []
    methods = []
    total_duration = sum(s["duration"] for s in segments) or 1.0
    filmed_duration = 0.0
    hud_shown = {}

    def report_percent(fraction_of_filming):
        if progress_percent is not None:
            progress_percent(10.0 + 80.0 * fraction_of_filming)

    collector = None
    on_poll = None
    if single_pass:
        from .replay_api import ScanCollector
        collector = ScanCollector()

        def on_poll(t):
            seen = collector.poll(api, t)
            if match_length > 0:
                report_percent(min(1.0, seen / match_length))

    try:
        api.set_playback(paused=True, speed=1.0)
        _enc, _reason, _chosen = detect_encoder_report(ffmpeg)
        progress(f"エンコーダ判定：{encoder_label(_enc)}"
                 f"（{_reason}）")
        if recorder is not None:
            mode = "fps_attach"
        elif single_pass:
            # Lock onto the selected character BEFORE filming
            # (Aimin 2026-12-14: キャラはちゃんと選ぶこと).
            # No probe playback: that would replay the opening
            # twice.  Follow is instead verified by the camera
            # movement check inside the recording itself, and
            # fixed-camera footage is discarded there.
            progress(f"対象キャラにカメラ固定します："
                     f"{_player_label(player)}")
            try:
                set_fps_attach_camera(api, player, progress)
                mode = "fps_attach"
            except RoastMaterialError as exc:
                if str(exc) == "CANCELLED_NO_RETRY":
                    raise
                progress(f"FPSアタッチが使えませんでした：{exc}。"
                         "俯瞰アタッチで固定します")
                set_auto_overhead_camera(api, player, progress)
                mode = "attach"
        else:
            mode = probe_camera_follow(api, player, segments[0],
                                       progress, stop=stop,
                                       players=players)
        hud_shown = apply_hud(api, progress)
        report_percent(0.0)
        for segment in segments:
            if stop is not None and stop.is_set():
                raise RoastMaterialError("停止しました")
            index = segment["index"]
            progress(
                f"撮影中 {index + 1}/{len(segments)}："
                f"試合{segment['start'] / 60:.1f}〜"
                f"{segment['end'] / 60:.1f}分")
            clip = work / f"scene-{index:03d}.mp4"
            if recorder is not None:
                recorder(api, player, segment, clip, progress, stop)
                if on_poll is not None:
                    on_poll(segment["end"])
                methods.append("test")
            else:
                base = filmed_duration

                def on_fraction(frac, base=base, segment=segment):
                    report_percent(
                        (base + frac * segment["duration"])
                        / total_duration)

                methods.append(film_segment(
                    api, player, segment, clip, ffmpeg, ffprobe,
                    progress, stop=stop, mode=mode,
                    on_fraction=on_fraction, players=players,
                    speed=speed, on_poll=on_poll))
            filmed_duration += segment["duration"]
            report_percent(filmed_duration / total_duration)
            if not clip.is_file() or clip.stat().st_size == 0:
                raise RoastMaterialError(
                    f"分割{index + 1}のクリップが残りませんでした")
            clips.append(clip)
            write_plan(
                work, material=material, events=events_path,
                segments=segments, scenes=scenes,
                player=player, match_length=match_length,
                clips=clips, mode="full",
                capture_speed=speed,
                scan_events=list(
                    collector.collected if collector is not None
                    else scan_result.events or []),
                timeline=list(
                    collector.timeline if collector is not None
                    else getattr(scan_result, "timeline", [])
                    or []))
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass

    if single_pass:
        # Final cumulative fetch, then judge whether the
        # simultaneous polls really saw the match.  If the
        # game-side recording did not advance the live-client
        # feed, fall back to a standalone scan (second pass)
        # rather than ship an empty events JSON.
        collector.poll(api, match_length)
        progress(
            f"同時スキャン結果：イベント{len(collector.collected)}件／"
            f"タイムライン{len(collector.timeline)}件／"
            f"再生位置の最大{collector.max_time_seen:.0f}秒"
            f"（試合{match_length:.0f}秒）／"
            f"ポーリング{collector.poll_count}回")
        if collector.coverage_ok(match_length):
            scan_result = collector.finish(match_length)
            progress("スキャンと録画を同時に完了しました"
                     "（再生は一度だけ）")
        else:
            progress("同時スキャンでイベントを取り切れませんでした"
                     "（録画中にイベント取得が進まなかった可能性）。"
                     "スキャンだけ追加で実行します")
            from .replay_api import scan_match
            scan_result = scan_match(api, stop=stop, speed=8.0)
        scenes = extract_scenes(scan_result.events, player, players)
        kills = sum(1 for s in scenes if s["kind"] == "kill")
        deaths = sum(1 for s in scenes if s["kind"] == "death")
        assists = sum(1 for s in scenes if s["kind"] == "assist")
        progress(f"スキャン結果：{kills}キル{deaths}デス"
                 f"{assists}アシスト（イベントJSONに記録します）")

    progress("素材動画を結合しています…")
    if progress_percent is not None:
        progress_percent(90.0)
    assemble(clips, segments, material, ffmpeg, work,
             ffprobe=ffprobe, progress=progress)
    verify_clip_not_black(material, ffmpeg, progress)
    if progress_percent is not None:
        progress_percent(100.0)
    document = full_events_document(
        scenes, segments, player, match_length, material.name,
        capture_speed=speed,
        scan_events=list(scan_result.events or []),
        hud=hud_shown or dict(HUD_FIELDS),
        filming_methods=methods,
        timeline=list(getattr(scan_result, "timeline", []) or []),
        timeline_errors=list(
            getattr(scan_result, "timeline_errors", []) or []))
    events_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=1),
        encoding="utf-8")
    progress("フル解説素材ができました。素材MP4とイベントJSONの"
             "2つをClaudeチャットに投げてください")
    return {"material": str(material), "events": str(events_path),
            "folder": str(root), "scenes": len(scenes),
            "segments": len(segments), "test_mode": False,
            "mode": "full", "capture_speed": speed,
            "single_pass": bool(single_pass),
            "scan_result": scan_result,
            "kills": kills, "deaths": deaths, "assists": assists}
