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


def _label_filter(ass_path, fontfile):
    """Montage-proven subtitle burn (production_render): the ASS path
    is single-quoted and escaped, with fontsdir beside the JP font.
    The old roast code used unquoted ``ass=<path>``, which breaks on
    Windows drive-letter paths -- that was the assemble failure."""
    from montage_studio.media import escape_filter_path
    fontsdir = str(Path(str(fontfile)).parent) if fontfile else "."
    return (f"subtitles=filename='{escape_filter_path(str(ass_path))}'"
            f":fontsdir='{escape_filter_path(fontsdir)}'")


def _drawtext_filters(segments, fontfile):
    """Fallback label burn, same drawtext shape as production_render."""
    from montage_studio.media import escape_filter_path
    parts = []
    for segment in segments:
        start = segment["video_start"]
        end = start + segment["duration"]
        for i, scene in enumerate(segment["scenes"]):
            text = scene_label(scene)
            for ch in "\\':%":
                text = text.replace(ch, "\\" + ch)
            parts.append(
                f"drawtext=fontfile='{escape_filter_path(fontfile)}'"
                f":text='{text}':fontsize=54:fontcolor=white"
                f":borderw=4:bordercolor=black:x=48:y={40 + i * 68}"
                f":box=1:boxcolor=black@0.55:boxborderw=10"
                f":enable='between(t,{start:.3f},{end:.3f})'")
    return parts


def assemble(clips, segments, output, ffmpeg, work_dir,
             runner=None, ffprobe=None, progress=lambda line: None,
             ass_path=None):
    """Join filmed clips into the material MP4 (1080p60, labels).

    Reuses the montage-proven join instead of a hand-rolled graph:
    an ffconcat list (one decoder, like _assemble_concat) plus
    media.call / prepare_candidate / verify_candidate from
    montage_studio.media, and the quoted subtitles= burn from
    production_render with a drawtext fallback.  The previous
    version opened every clip as its own input (15 decoders at
    1080p60) and used unquoted ass=<windows path>; it failed on
    the PC at the join step with no usable error.
    """
    from montage_studio import media
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    clips = [Path(c) for c in clips]
    if not clips:
        raise RoastMaterialError("結合するクリップがありません")
    for clip in clips:
        if not clip.is_file():
            raise RoastMaterialError(f"クリップが見つかりません：{clip}")
    if ass_path is None:
        ass_path = work_dir / "roast_labels.ass"
        ass_path.write_text(build_ass(segments), encoding="utf-8")
    else:
        ass_path = Path(ass_path)
    # ffconcat list beside the clips, basenames only (-safe 1),
    # the same shape _assemble_concat writes.
    lst = media.prepare_candidate(work_dir / "roast_segments.ffconcat")
    with lst.open("x", encoding="utf-8") as f:
        f.write("ffconcat version 1.0\n")
        for clip in clips:
            name = clip.name.replace("'", "'\\''")
            f.write(f"file '{name}'\n")
    total = sum(s["duration"] for s in segments)
    try:
        from montage_studio.production_render import find_jp_font
        fontfile = find_jp_font()
    except Exception:
        fontfile = None
    base_vf = f"fps={FPS},scale=1920:1080,format=yuv420p,setsar=1"
    attempts = [("字幕ラベル", base_vf + "," + _label_filter(ass_path, fontfile))]
    if fontfile:
        attempts.append(("drawtextラベル",
                         base_vf + "," + ",".join(
                             _drawtext_filters(segments, fontfile))))
    attempts.append(("ラベルなし", base_vf))
    log_path = work_dir / "ffmpeg_assemble.log"
    errors = []
    for label, vf in attempts:
        candidate = media.prepare_candidate(work_dir / "candidate.mp4")
        argv = [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
                "-n", "-f", "concat", "-safe", "1",
                "-protocol_whitelist", "file,pipe", "-i", str(lst),
                "-f", "lavfi", "-t", f"{total:.3f}",
                "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-filter_complex", f"[0:v]{vf}[vout]",
                "-map", "[vout]", "-map", "1:a",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-r", str(FPS), "-fps_mode", "cfr",
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", str(candidate)]
        try:
            if runner is not None:
                runner(argv)
            else:
                media.call(argv, timeout=1800)
            media.verify_candidate(candidate, expected_seconds=total,
                                   ffprobe=ffprobe, tolerance=1.0)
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
        if label != "字幕ラベル":
            progress(f"結合は{label}で完了しました"
                     f"（詳細：{log_path}）")
        return output
    raise RoastMaterialError(
        "素材動画の結合に失敗しました。撮影済みクリップは残っています"
        f"（{work_dir}）。ffmpegのエラー：\n" + "\n".join(errors))


def _plan_path(work_dir):
    return Path(work_dir) / "roast_plan.json"


def write_plan(work_dir, *, material, events, segments, scenes,
               player, match_length, clips):
    """Persist everything the join needs, before filming ends, so a
    failed join can be retried without re-filming."""
    plan = {
        "schema": SCHEMA,
        "material": str(material), "events": str(events),
        "match_length": match_length,
        "player": {k: _field(player, k)
                   for k in ("name", "riot_id", "champion", "team")},
        "clips": [Path(c).name for c in clips],
        "segments": segments, "scenes": scenes,
    }
    _plan_path(work_dir).write_text(
        json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    return plan


def reassemble(root, ffmpeg=None, ffprobe=None,
               progress=lambda line: None):
    """Retry only the join for an already-filmed roast folder.

    Works for new folders (roast_plan.json) and for the folder the
    old version left behind (scene-*.mp4 clips + roast_labels.ass,
    no plan): segment timings are then rebuilt from clip durations
    and the existing ASS labels are reused as-is.
    """
    from montage_studio.media import tools as media_tools
    root = Path(root)
    work = root / ".autocine" / "roast"
    if not work.is_dir():
        # root itself may be the work dir
        work = root if (root / "roast_labels.ass").exists() or \
            list(root.glob("scene-*.mp4")) else work
    if ffmpeg is None or ffprobe is None:
        ffmpeg, ffprobe = media_tools(ffmpeg, ffprobe,
                                      prefer_nvenc=False)
    plan_file = _plan_path(work)
    if plan_file.is_file():
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        clips = [work / name for name in plan["clips"]]
        segments = plan["segments"]
        material = Path(plan["material"])
        events_path = Path(plan["events"])
        assemble(clips, segments, material, ffmpeg, work,
                 ffprobe=ffprobe, progress=progress)
        document = events_document(plan["scenes"], segments,
                                   plan["player"],
                                   plan["match_length"], material.name)
        events_path.write_text(
            json.dumps(document, ensure_ascii=False, indent=1),
            encoding="utf-8")
        scenes = plan["scenes"]
    else:
        clips = sorted(work.glob("scene-*.mp4"))
        if not clips:
            raise RoastMaterialError(
                f"撮影済みクリップが見つかりません：{work}")
        from montage_studio import media
        segments = []
        cursor = 0.0
        for i, clip in enumerate(clips):
            dur = media.duration(media.probe(clip, ffprobe))
            segments.append({"index": i, "start": cursor,
                             "end": cursor + dur, "duration": dur,
                             "video_start": cursor, "scenes": []})
            cursor += dur
        stamp = root.name.split("_roast")[0] or "roast"
        material = root / f"{stamp}_roast_material.mp4"
        events_path = root / f"{stamp}_roast_events.json"
        ass = work / "roast_labels.ass"
        assemble(clips, segments, material, ffmpeg, work,
                 ffprobe=ffprobe, progress=progress,
                 ass_path=ass if ass.is_file() else None)
        document = {
            "schema": SCHEMA, "material_video": material.name,
            "note": ("旧版で撮影済みのクリップから結合だけ再試行して"
                     "復旧した素材です。場面の詳細は素材MP4の"
                     "ラベルを見てください。"),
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
                not list(root.glob("*_roast_material.mp4")):
            candidates.append(root)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)



class _TopFollowPlan:
    """Constant manual-top offset plan for build_sequence_keyframes.

    The offset is the measured top-minus-target delta from the
    montage sampling attach, so framing matches the manual top
    camera; only the position follows the sampled target track.
    """

    def __init__(self, offset, fov=60.0):
        self._offset = tuple(float(v) for v in offset)
        self._fov = float(fov)

    def offset_at(self, t):
        return self._offset

    def rotation_at(self, t):
        from core.camera_tuning import target_center_rotation
        return target_center_rotation(self._offset)

    def fov_at(self, t):
        return self._fov


def film_segment(api, player, segment, webm_path, progress, stop=None):
    """Film one segment with the camera actually following.

    Same proven route as montage _record_game_side: sample the
    target trajectory with the fps attach, build sequence
    keyframes from it, POST the sequence, then game-side record.
    The old roast code called record_game_take alone after only
    setting cameraAttached once; /replay/recording does not follow
    the attached selection by itself, so the camera stayed put on
    the PC (2026-12-14) even though the log said "追従".
    """
    from montage_studio.game_recording import record_game_take
    from montage_studio.live_capture import (_attach_for_sampling,
                                            _restore_manual_camera)
    from montage_studio.sequence_capture import (
        build_sequence_keyframes, clear_sequence, post_sequence,
        sample_target_trajectory, sequence_enabled)
    if not sequence_enabled():
        raise RoastMaterialError(
            "キーフレーム撮影が無効なため対象追従カメラが成立しません")
    start, end = segment["start"], segment["end"]
    try:
        initial_offset = _attach_for_sampling(api, player)
        progress("対象の軌道を読み取ります（カメラ追従のため）")
        samples = sample_target_trajectory(
            api, start, end, stop=stop,
            progress=lambda _line: None)
    finally:
        _restore_manual_camera(api, player, progress)
    offset = initial_offset
    if not offset or math.sqrt(sum(v * v for v in offset)) < 100.0:
        offset = (0.0, 1500.0, -1000.0)
    sequence = build_sequence_keyframes(
        samples, _TopFollowPlan(offset), start, end)
    # Pre-filming verification: the keyframed camera must actually
    # move with the target, not sit at one absolute position.
    positions = sequence.get("cameraPosition") or []
    if len(positions) < 2:
        raise RoastMaterialError("カメラ追従キーフレームを作れませんでした")
    def _pos(p):
        v = p.get("value") if isinstance(p, dict) else p
        if isinstance(v, dict):
            return (v.get("x", 0), v.get("y", 0), v.get("z", 0))
        return tuple(v)
    first, last = _pos(positions[0]), _pos(positions[-1])
    spread = max(
        math.dist(_pos(positions[0]), _pos(p)) for p in positions)
    target_spread = max(
        math.dist(samples[0][1], s[1]) for s in samples)
    progress(f"カメラ追従キーフレーム{len(positions)}点"
             f"（カメラ移動量{spread:.0f}／対象移動量{target_spread:.0f}）")
    if target_spread > 300.0 and spread < target_spread * 0.5:
        raise RoastMaterialError(
            "カメラが対象に追従するキーフレームになっていません"
            f"（カメラ移動量{spread:.0f}／対象移動量{target_spread:.0f}）")
    try:
        post_sequence(api, sequence)
        return record_game_take(api, str(webm_path), start, end,
                                stop=stop, progress=progress)
    finally:
        try:
            clear_sequence(api)
        except Exception:
            pass
        _restore_manual_camera(api, player, progress)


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
    record = recorder  # None = film_segment (sequence follow camera)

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
            if record is not None:
                record(api, str(webm), segment["start"],
                       segment["end"], stop=stop)
            else:
                film_segment(api, player, segment, webm,
                             progress, stop=stop)
            evidence = probe_game_recording(
                webm, ffprobe, expected_seconds=segment["duration"])
            clip = work / f"scene-{index:03d}.mp4"
            convert_game_recording(
                ffmpeg, webm, clip,
                retime=bool(evidence.get("retime_required")))
            clips.append(clip)
    finally:
        _leave_paused(api)

    write_plan(work, material=material, events=events_path,
               segments=segments, scenes=scenes, player=player,
               match_length=match_length, clips=clips)
    progress("素材動画を結合しています…")
    assemble(clips, segments, material, ffmpeg, work,
             ffprobe=ffprobe, progress=progress)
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
