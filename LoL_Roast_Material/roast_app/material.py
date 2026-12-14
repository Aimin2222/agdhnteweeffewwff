# -*- coding: utf-8 -*-
"""Roast-commentary highlight material export (separate app).

Aimin's decision (2026-12-14): template roast scripts are garbage.
The app therefore does NOT write commentary or synthesize voice.
It only films every kill / death / assist scene of the selected
player from the ROFL (normal top view following the target, HUD
visible so Muse can read HP/items/cooldowns from the footage)
and exports:

* ``<name>_roast_material.mp4``  1080p60, scene labels burned in
  (match time + KILL/DEATH/ASSIST + opponent champion)
* ``<name>_roast_events.json``   event facts + where each scene
  sits inside the material video

Aimin drops both files into the Muse; Muse watches the
footage, writes the roast (skill usage, positioning, ...), and
produces the voiced/subtitled final video there.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import time
from pathlib import Path

SCHEMA = "AC_ROAST_MATERIAL_V1"
PRE_SECONDS = 10.0    # context before the event (skill usage etc.)
POST_SECONDS = 6.0    # aftermath
FPS = 60


class RoastMaterialError(RuntimeError):
    """Material export failed; montage production is unaffected."""


def _norm(name):
    return re.sub(r"\s+", "", str(name or "")).casefold()


def _aliases(player):
    if player is None:
        return set()
    if hasattr(player, "aliases"):
        try:
            # Player.aliases() includes the champion name; events
            # carry player names, and a mirror match would make the
            # champion alias match the opponent.  Drop it.
            champion = _norm(getattr(player, "champion", ""))
            selection = _norm(getattr(player, "selection_name", ""))
            return {a for a in player.aliases()
                    if a not in (champion, selection)}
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
    rows.sort(key=lambda r: r["time"])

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


def build_ass(segments, credit="酷評解説用ハイライト素材"):
    """ASS labels: one per scene, shown for its whole segment."""
    def ts(x):
        x = max(0.0, x)
        return f"{int(x // 3600)}:{int(x % 3600 // 60):02d}:{x % 60:05.2f}"

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding",
        "Style: Label,Noto Sans CJK JP,54,&H00FFFFFF,&H000000FF,"
        "&H00000000,&HAA000000,-1,0,0,0,100,100,0,0,3,2,0,7,48,48,40,1",
        "Style: Credit,Noto Sans CJK JP,30,&H00CCCCCC,&H000000FF,"
        "&H00000000,&H88000000,0,0,0,0,100,100,0,0,1,2,0,3,40,40,36,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text",
    ]
    total = 0.0
    for segment in segments:
        start = segment["video_start"]
        end = start + segment["duration"]
        total = end
        labels = "\\N".join(scene_label(s) for s in segment["scenes"])
        lines.append(
            f"Dialogue: 0,{ts(start)},{ts(end)},Label,,0,0,0,,{labels}")
    if total > 6:
        lines.append(
            f"Dialogue: 0,{ts(total - 6)},{ts(total)},Credit,,0,0,0,,"
            f"{credit}")
    return "\n".join(lines) + "\n"


def events_document(scenes, segments, player, match_length,
                    material_name):
    totals = {"kills": 0, "deaths": 0, "assists": 0}
    for scene in scenes:
        totals[{"kill": "kills", "death": "deaths",
                "assist": "assists"}[scene["kind"]]] += 1
    return {
        "schema": SCHEMA,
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


def _run(argv, timeout=1800):
    proc = subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode:
        raise RoastMaterialError(
            "ffmpegの実行に失敗しました: "
            + (proc.stderr or "")[-400:])
    return proc


def assemble(clips, segments, output, ffmpeg, work_dir,
             runner=None):
    """Concat filmed clips, burn labels, silent AAC, 1080p60."""
    run = runner or _run
    work_dir = Path(work_dir)
    ass_path = work_dir / "roast_labels.ass"
    ass_path.write_text(build_ass(segments), encoding="utf-8")
    inputs = []
    filters = []
    for i, clip in enumerate(clips):
        inputs += ["-i", str(clip)]
        filters.append(
            f"[{i}:v]fps={FPS},scale=1920:1080,"
            f"format=yuv420p,setsar=1[v{i}]")
    n = len(clips)
    filters.append(
        "".join(f"[v{i}]" for i in range(n))
        + f"concat=n={n}:v=1:a=0[vcat]")
    from montage_studio.media import escape_filter_path
    filters.append(
        f"[vcat]ass={escape_filter_path(str(ass_path))}[vout]")
    total = sum(s["duration"] for s in segments)
    argv = [str(ffmpeg), "-y", "-v", "error", "-nostdin"] + inputs + [
        "-f", "lavfi", "-t", f"{total:.3f}",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", f"{n}:a",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-r", str(FPS), "-fps_mode", "cfr",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
        "-movflags", "+faststart", str(output)]
    run(argv)
    return output


def produce_material(api, player, players, scan_result, output_dir,
                     *, progress=lambda line: None, stop=None,
                     recorder=None, ffmpeg=None, ffprobe=None,
                     now=None):
    """Film all kill/death/assist scenes and export MP4 + JSON.

    ``recorder(api, webm_path, start, end, stop)`` is a test seam;
    the default is game-side recording (lolnam style) with the
    manual top camera following the target and the HUD left
    visible for analysis.
    """
    from montage_studio.game_recording import (convert_game_recording,
                                  probe_game_recording,
                                  record_game_take)
    from montage_studio.live_capture import (_leave_paused,
                                            _prepare_capture_state)
    from montage_studio.media import tools as media_tools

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
    kills = sum(1 for s in scenes if s["kind"] == "kill")
    deaths = sum(1 for s in scenes if s["kind"] == "death")
    assists = sum(1 for s in scenes if s["kind"] == "assist")
    progress(f"酷評素材：{kills}キル{deaths}デス{assists}アシスト、"
             f"{len(segments)}場面を撮影します")

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    champion = re.sub(r"[^\w\-]+", "_",
                      _field(player, "champion") or "target")
    root = Path(output_dir) / f"{stamp}_{champion}_roast"
    suffix = 1
    while root.exists():
        suffix += 1
        root = Path(output_dir) / f"{stamp}_{champion}_roast-{suffix}"
    work = root / ".autocine" / "roast"
    work.mkdir(parents=True)
    material = root / f"{stamp}_{champion}_roast_material.mp4"
    events_path = root / f"{stamp}_{champion}_roast_events.json"

    if ffmpeg is None or ffprobe is None:
        ffmpeg, ffprobe = media_tools(ffmpeg, ffprobe,
                                      prefer_nvenc=False)
    record = recorder or (
        lambda a, path, start, end, stop=None: record_game_take(
            a, path, start, end, stop=stop, progress=progress))

    clips = []
    try:
        _prepare_capture_state(api, player, progress,
                               expected_length=match_length)
        for segment in segments:
            if stop is not None and stop.is_set():
                raise RoastMaterialError("停止しました")
            index = segment["index"]
            labels = " / ".join(scene_label(s)
                                 for s in segment["scenes"])
            progress(f"撮影中 {index + 1}/{len(segments)}：{labels}")
            webm = work / f"scene-{index:03d}-game.webm"
            record(api, str(webm), segment["start"], segment["end"],
                   stop=stop)
            evidence = probe_game_recording(
                webm, ffprobe, expected_seconds=segment["duration"])
            clip = work / f"scene-{index:03d}.mp4"
            convert_game_recording(
                ffmpeg, webm, clip,
                retime=bool(evidence.get("retime_required")))
            clips.append(clip)
    finally:
        _leave_paused(api)

    progress("素材動画を結合しています…")
    assemble(clips, segments, material, ffmpeg, work)
    document = events_document(scenes, segments, player, match_length,
                               material.name)
    events_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=1),
        encoding="utf-8")
    progress("酷評素材ができました。素材MP4とイベントJSONの2つを"
             "Museチャットに投げてください")
    return {"material": str(material), "events": str(events_path),
            "folder": str(root), "scenes": len(scenes),
            "segments": len(segments),
            "kills": kills, "deaths": deaths, "assists": assists}
