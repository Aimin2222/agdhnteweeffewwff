"""dor.gg recording JSON import: events, roster and sync without OCR.

Core logic only (dor-json-design.md steps 1-2); the GUI connection is a
later step and desktop.py is untouched here. Nothing in this module
touches tkinter.

dor.gg writes two JSON files per match next to the full recording:

* ``TotalEvents.json`` -- playerList (ORDER/CHAOS, ``name#tag`` ->
  champion), totalEvents (EventTime is match time; ChampionKill
  participants are tag-less player names) and playerPuuidMap (ignored:
  never stored, shown or copied anywhere).
* ``ClipEvents.json`` -- the full recording entry
  ``clipData{eventType:"Full", clipEndTime}``, highlight clips
  (``recOffsetSec`` / ``clipEndTime``, both match time) and
  ``basicGameData`` (the recorder's own summonerName / champion).

Sync needs no Tesseract and no manual anchors: ``clipEndTime`` of the
Full entry is the match time at the moment recording stopped, so

    offset d = recording duration - Full.clipEndTime
    recording time = match time + d

The offset is converted to the existing planner.Sync two anchors with
slope exactly 1 and handed over as ``project["sync"]`` plus
``project["sync_method"]="DOR_JSON"``. Events are converted to the
existing AC_MONTAGE_EVENT_EXPORT_V1 shape (ALL ChampionKills, never
filtered to the target), so planner.py / production.py need no change
and the kill-list checkbox exclusion (exclude_event_ids) works as-is.

Failure policy (design section 5, relaxed in fix65): never guess the
sync, but do not reject a same-match pair over ClipEvents format
differences either.  TotalEvents is the source of truth; minor
ClipEvents mismatches load with warnings (see _parse_clip_events).
Only a pair that really looks like different matches, inconsistent
TotalEvents and duplicate tag-less player names raise PlanError with
a clear Japanese reason and the next action to take. Recoverable oddities are warnings:
a missing GameEnd (match length falls back to basicGameData
gameDuration or the Full clipEndTime), a recording filename that does
not match the Full entry when the sync offset is still plausible
(renamed recording; production needs an explicit confirmation because
the JSON may be from another match -- dor.gg overwrites the JSON in
the same folder on the next match), recording ended before GameEnd,
recording started after match start, unknown dor.gg version and
assist-list differences in highlight clips. A filename mismatch whose
sync offset is implausible stops: the combination cannot be the same
match.

3D filming (capture) is not allowed on the dor path in v1: the
generated export is for recording editing and has not passed the ROFL
re-scan identity check (live_capture.match_scan). Use
ensure_capture_allowed() before production starts.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from core.players import Player, norm as _player_norm
from core.scanner import Kill
from .dor_clips import (REPLAY_OFFSETS_NAME, assign_clips, build_clips,
                        clip_status_label, parse_replay_offsets,
                        safe_folder_path, validate_dor_filename)
from .planner import FPS, PlanError, Sync, norm

EXPORT_SCHEMA = "AC_MONTAGE_EVENT_EXPORT_V1"
EXPORT_IDENTITY = "DOR_JSON_OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED"
SYNC_METHOD = "DOR_JSON"
TOTAL_EVENTS_NAME = "TotalEvents.json"
CLIP_EVENTS_NAME = "ClipEvents.json"
MAX_JSON = 2 * 1024 * 1024
EXPECTED_PLAYERS = 10
# dor.gg versions whose JSON shape has been seen in a real sample.
# Anything else still loads when validation passes, with a warning.
KNOWN_APP_VERSIONS = frozenset({"1.9.4"})
# Design 1.6 initial proposal: an offset beyond these bounds (recording
# started long before the match, or well after match start) needs an
# explicit confirmation in the GUI instead of silently proceeding.
OFFSET_CONFIRM_BEFORE_SECONDS = 180.0
OFFSET_CONFIRM_AFTER_SECONDS = 60.0

_INCONSISTENT = ("イベント情報に不整合があります。"
                 "別試合の JSON が混ざっていないか確認してください")


@dataclass(frozen=True)
class DorPlayer(Player):
    """A roster entry from dor.gg playerList.

    aliases() deliberately excludes the champion name (design 2.3):
    totalEvents participants are player names, and adding the champion
    could misjudge kills (mirror match, a player named like a champion).
    Only the tag-less name and the full ``name#tag`` identify a player.
    """

    def aliases(self) -> set:
        return {norm(a) for a in (self.name, self.riot_id) if a and norm(a)}

    def display_aliases(self) -> list:
        """Raw alias strings for project["player_aliases"] / the GUI field."""
        out = []
        for alias in (self.name, self.riot_id):
            if alias and alias not in out:
                out.append(alias)
        return out


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _require(condition, message):
    if not condition:
        raise PlanError(message)


def load_dor_json(path, label):
    """Read one dor.gg JSON file (2MiB cap, UTF-8 with optional BOM).

    Every failure is a PlanError naming the file, never a raw
    OSError/JSONDecodeError leaking into the GUI.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        raise PlanError(f"{label} のパスが空です")
    if not isinstance(label, str) or not label.strip():
        raise PlanError("dor.gg JSON の名前が不正です")
    p = Path(path)
    if not p.is_file():
        raise PlanError(
            f"dor.gg の JSON が見つかりません：{p.name}。"
            "録画と同じフォルダに TotalEvents.json と ClipEvents.json "
            "があるか確認してください")
    try:
        if p.stat().st_size > MAX_JSON:
            raise PlanError(f"{label} が大きすぎます。dor.gg の試合フォルダの"
                            "ファイルか確認してください")
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except PlanError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PlanError(
            f"{label} を読み取れませんでした。"
            "dor.gg の試合フォルダのファイルか確認してください") from e


def _parse_roster(player_list):
    """playerList -> (players, warnings). Stops on duplicate names."""
    _require(isinstance(player_list, dict),
             "TotalEvents.json の選手一覧（playerList）が読み取れませんでした")
    players = []
    seen_names = {}
    slot = 0
    for team in ("ORDER", "CHAOS"):
        members = player_list.get(team)
        _require(isinstance(members, dict) and members,
                 "TotalEvents.json の選手一覧（playerList）が読み取れませんでした")
        for riot_id, champion in members.items():
            _require(isinstance(riot_id, str) and isinstance(champion, str)
                     and champion.strip(), _INCONSISTENT)
            name, sep, tag = riot_id.rpartition("#")
            _require(bool(sep) and bool(name.strip()) and bool(tag.strip()),
                     _INCONSISTENT)
            key = norm(name)
            if key in seen_names:
                raise PlanError(
                    "同じ名前のプレイヤーが複数いるため、"
                    "キルの対象を判別できません")
            seen_names[key] = riot_id
            players.append(DorPlayer(
                slot=slot, name=name, riot_id=riot_id, summoner=riot_id,
                champion=champion.strip(), team=team,
                raw_champion=champion.strip(), selection_name=""))
            slot += 1
    warnings = []
    if len(players) != EXPECTED_PLAYERS:
        warnings.append(
            f"選手が{len(players)}人です（通常は10人）。"
            "カスタム／ボット戦の可能性があります")
    return players, warnings


def _parse_total_events(data):
    """Validate TotalEvents.json.

    Returns (players, kill_rows, all_events_by_id, game_end_time,
    warnings). game_end_time is None when the JSON has no GameEnd
    (dor.gg sometimes writes the JSON before the end event lands);
    the caller then falls back to gameDuration / Full clipEndTime.
    kill_rows are normalized AC_MONTAGE_EVENT_EXPORT_V1 event dicts
    for ALL ChampionKills. playerPuuidMap is ignored.
    """
    _require(isinstance(data, dict),
             "TotalEvents.json を読み取れませんでした。"
             "dor.gg の試合フォルダのファイルか確認してください")
    players, warnings = _parse_roster(data.get("playerList"))
    by_name = {norm(p.name): p for p in players}
    raw_events = data.get("totalEvents")
    _require(isinstance(raw_events, list) and 1 <= len(raw_events) <= 20000,
             "TotalEvents.json のイベント一覧（totalEvents）が"
             "読み取れませんでした")
    seen_ids = set()
    by_id = {}
    kill_rows = []
    game_starts = []
    game_ends = []
    previous_time = None
    for raw in raw_events:
        _require(isinstance(raw, dict), _INCONSISTENT)
        event_id = raw.get("EventID")
        event_name = raw.get("EventName")
        event_time = raw.get("EventTime")
        _require(type(event_id) is int and event_id >= 0
                 and isinstance(event_name, str) and event_name
                 and _is_number(event_time) and event_time >= 0,
                 _INCONSISTENT)
        _require(event_id not in seen_ids, _INCONSISTENT)
        seen_ids.add(event_id)
        event_time = float(event_time)
        _require(previous_time is None or event_time >= previous_time,
                 _INCONSISTENT)
        previous_time = event_time
        by_id[event_id] = raw
        if event_name == "GameStart":
            game_starts.append(event_time)
        elif event_name == "GameEnd":
            game_ends.append(event_time)
        elif event_name == "ChampionKill":
            killer = raw.get("KillerName")
            victim = raw.get("VictimName")
            assisters = raw.get("Assisters", [])
            _require(isinstance(killer, str) and norm(killer) in by_name
                     and isinstance(victim, str) and norm(victim) in by_name
                     and isinstance(assisters, list)
                     and all(isinstance(a, str) and norm(a) in by_name
                             for a in assisters),
                     _INCONSISTENT)
            deduped = []
            for a in assisters:
                if norm(a) not in {norm(x) for x in deduped}:
                    deduped.append(a)
            kill_rows.append({
                "event_id": event_id,
                "time": event_time,
                "killer": killer,
                "victim": victim,
                "assisters": deduped,
            })
    _require(len(game_starts) == 1 and len(game_ends) <= 1,
             "イベント情報に不整合があります（試合開始／終了が複数）。"
             "同じ試合の TotalEvents.json と ClipEvents.json か"
             "確認してください")
    game_end = game_ends[0] if game_ends else None
    if game_end is not None:
        _require(game_end > 0 and previous_time <= game_end,
                 _INCONSISTENT)
    _require(bool(kill_rows),
             "この試合にキルがありませんでした。"
             "別の試合の録画と JSON を選んでください")
    return players, kill_rows, by_id, game_end, warnings


def _coerce_event_id(value):
    """EventID as int, accepting int-valued float / numeric string.

    dor.gg version differences write ids in these shapes; anything
    else is not an id (None).
    """
    if type(value) is int:
        return value
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# Highlight eventData cross-check tolerances (fix65).  recOffsetSec is
# only approximate (about 1s off on PC) and clip EventTime may be
# rounded, so the old +-0.01s checks rejected same-match pairs.
_EVENT_TIME_TOLERANCE = 2.0
_CLIP_WINDOW_TOLERANCE = 2.0


def _parse_clip_events(data, players, events_by_id):
    """Validate ClipEvents.json against the roster and total events.

    Returns (full_filename, full_clip_end, basic_game_data, warnings,
    highlights) where highlights are (filename, event_type,
    rec_offset, clip_end, event_ids) for clip assignment.

    fix65: TotalEvents is the source of truth.  Format differences,
    missing fields and minor mismatches in ClipEvents (rounded
    EventTime, approximate recOffsetSec, champion-name spelling,
    unknown extra entries, a highlight event the total list does not
    have yet) load with warnings, dropping only the affected entry /
    event id.  The load stops only when the pair really looks like
    different matches: several checkable highlight events and none of
    them matches the total list, or no highlight event matches AND
    basicGameData's summoner is not in the roster.  Every stop names
    the concrete condition instead of a generic pair-mismatch line.
    """
    _require(isinstance(data, dict),
             "ClipEvents.json を読み取れませんでした。"
             "dor.gg の試合フォルダのファイルか確認してください")
    by_name = {norm(p.name): p for p in players}
    warnings = []
    skipped_entries = []
    full_entries = []
    highlights = []
    for filename, entry in data.items():
        if filename == "basicGameData":
            continue
        # fix26-12: entry names become paths in the match folder;
        # traversal / separator / absolute names stop here.
        validate_dor_filename(filename)
        if not isinstance(entry, dict) \
                or not isinstance(entry.get("clipData"), dict):
            skipped_entries.append(filename)
            continue
        clip = entry["clipData"]
        event_type = clip.get("eventType")
        clip_end = clip.get("clipEndTime")
        if not isinstance(event_type, str) or not event_type \
                or not _is_number(clip_end) or clip_end <= 0:
            skipped_entries.append(filename)
            continue
        if event_type == "Full":
            full_entries.append((filename, float(clip_end)))
            continue
        event_data = entry.get("eventData", [])
        if not isinstance(event_data, list):
            warnings.append(
                f"クリップ {filename} のイベント情報（eventData）が"
                "読めなかったため、区間だけで読み込みました")
            event_data = []
        rec_offset = clip.get("recOffsetSec")
        if not _is_number(rec_offset) \
                or not 0 <= float(rec_offset) <= float(clip_end):
            times = [float(raw["EventTime"]) for raw in event_data
                     if isinstance(raw, dict)
                     and _is_number(raw.get("EventTime"))]
            derived = min(times) - 5.0 if times \
                else float(clip_end) - 15.0
            rec_offset = min(max(0.0, derived), float(clip_end))
            warnings.append(
                f"クリップ {filename} の開始位置（recOffsetSec）が"
                f"不正なため、{rec_offset:.1f}秒として読み込みました。"
                "この場面の位置がずれる場合があります")
        highlights.append([filename, event_type, float(rec_offset),
                           float(clip_end), event_data])
    if skipped_entries:
        warnings.append(
            f"ClipEvents.json の項目{len(skipped_entries)}件"
            f"（{skipped_entries[0]} など）は形式が違うため"
            "読み飛ばしました")
    _require(bool(full_entries),
             "全体録画の情報（Full）が ClipEvents.json にありません。"
             "同期できないため読み込めません。"
             "dor.gg で試合を録画し直すか、同じ試合の "
             "ClipEvents.json を置き直してください")
    if len(full_entries) > 1:
        # Several Full entries (re-record / copied folder): the one
        # ending latest covers the most match time.
        full_entries.sort(key=lambda item: item[1])
        warnings.append(
            f"全体録画の情報（Full）が{len(full_entries)}件あります。"
            f"一番長く録れている {full_entries[-1][0]} を使います")
    full_filename, full_clip_end = full_entries[-1]
    if highlights:
        last_highlight_end = max(h[3] for h in highlights)
        if full_clip_end + 1.0 < last_highlight_end:
            warnings.append(
                "ハイライトクリップの終了時刻が全体録画の終了時刻"
                f"より {last_highlight_end - full_clip_end:.1f}秒 "
                "後です。全体録画で補完できない場面は"
                "クリップだけで入ります")
    basic = data.get("basicGameData")
    if basic is not None and not isinstance(basic, dict):
        warnings.append(
            "basicGameData の形式が違うため、対象の自動選択は"
            "しませんでした。対象を手で選んでください")
        basic = None
    # Cross-check highlight eventData against TotalEvents (truth).
    checked = matched = 0
    unknown_ids = time_mismatches = window_outside = 0
    name_mismatches = champion_mismatches = broken_rows = 0
    first_unknown = None
    clip_highlights = []
    for filename, event_type, rec_offset, clip_end, event_data \
            in highlights:
        kept_ids = []
        for raw in event_data:
            if not isinstance(raw, dict):
                broken_rows += 1
                continue
            event_id = _coerce_event_id(raw.get("EventID"))
            if event_id is None:
                broken_rows += 1
                continue
            checked += 1
            total = events_by_id.get(event_id)
            if total is None:
                unknown_ids += 1
                if first_unknown is None:
                    first_unknown = (filename, event_id)
                continue
            clip_time = raw.get("EventTime")
            if _is_number(clip_time) and abs(
                    float(clip_time) - float(total["EventTime"])) \
                    > _EVENT_TIME_TOLERANCE:
                time_mismatches += 1
                continue
            matched += 1
            if raw.get("EventName") != total.get("EventName"):
                name_mismatches += 1
            total_time = float(total["EventTime"])
            if not rec_offset - _CLIP_WINDOW_TOLERANCE <= total_time \
                    <= clip_end + _CLIP_WINDOW_TOLERANCE:
                window_outside += 1
                continue
            kept_ids.append(event_id)
            if total.get("EventName") == "ChampionKill":
                for clip_key, total_key in (("KillerName", "KillerName"),
                                            ("VictimName", "VictimName")):
                    champion = raw.get(clip_key)
                    player = by_name.get(norm(total.get(total_key, "")))
                    if player is None or not isinstance(champion, str) \
                            or _player_norm(champion) \
                            != _player_norm(player.champion):
                        champion_mismatches += 1
                clip_assists = raw.get("Assisters", [])
                if isinstance(clip_assists, list):
                    total_champions = {
                        _player_norm(by_name[norm(a)].champion)
                        for a in total.get("Assisters", [])
                        if norm(a) in by_name}
                    clip_champions = {_player_norm(a) for a in clip_assists
                                      if isinstance(a, str)}
                    if clip_champions != total_champions:
                        warnings.append(
                            "ハイライト側のアシスト情報が全体イベントと"
                            "一部違います。全体イベントの方を使います")
        clip_highlights.append((filename, event_type, rec_offset,
                                clip_end, kept_ids))
    summoner = basic.get("summonerName") if isinstance(basic, dict) \
        else None
    summoner_in_roster = isinstance(summoner, str) and bool(summoner) \
        and any(norm(summoner) in (norm(p.riot_id), norm(p.name))
                for p in players)
    if checked and not matched and (checked >= 3
                                     or (isinstance(summoner, str)
                                         and summoner
                                         and not summoner_in_roster)):
        raise PlanError(
            "ClipEvents.json のハイライトイベント"
            f"{checked}件が、TotalEvents.json のイベントと"
            "1件も一致しませんでした"
            f"（全体イベントに無いID {unknown_ids}件／"
            f"時刻が{_EVENT_TIME_TOLERANCE:.0f}秒以上違うもの "
            f"{time_mismatches}件）。"
            "ClipEvents.json と TotalEvents.json が別試合のもの"
            "だと思われます。同じ試合のフォルダか確認してください")
    if unknown_ids:
        warnings.append(
            f"ハイライト側のイベント{unknown_ids}件"
            f"（{first_unknown[0]} の EventID {first_unknown[1]} など）"
            "が全体イベントにありませんでした。"
            "そのイベントだけ除いて読み込みました")
    if time_mismatches:
        warnings.append(
            f"ハイライト側のイベント{time_mismatches}件は全体イベント"
            f"と時刻が{_EVENT_TIME_TOLERANCE:.0f}秒以上違うため"
            "除いて読み込みました")
    if window_outside:
        warnings.append(
            f"ハイライト側のイベント{window_outside}件はクリップ区間"
            "の外にあるため、そのクリップには割り当てませんでした")
    if name_mismatches or champion_mismatches or broken_rows:
        warnings.append(
            "ハイライト側のイベント情報に全体イベントとの違いが"
            f"あります（イベント名 {name_mismatches}件／"
            f"チャンピオン名 {champion_mismatches}件／"
            f"読めない行 {broken_rows}件）。"
            "全体イベント（TotalEvents.json）の方を使います")
    return (full_filename, full_clip_end, basic or {}, warnings,
            clip_highlights)


def compute_sync(recording_duration, full_clip_end):
    """Offset and slope-1 Sync anchors from the recording length.

    offset d = duration - Full.clipEndTime; recording time is match
    time + d. Anchors cover the whole recording (design 3.1):
    video1 is frame-quantized like prepare()'s duration check, so the
    end anchor never exceeds the probed video length.  Some frame
    boundaries (for example 58477/60 = 974.616666...) round upward
    when written with six decimal places; move those boundaries one
    frame inward so even that legacy field representation stays inside
    the recording.  match1 moves by the same amount, preserving both
    the slope and the offset exactly.
    """
    _require(_is_number(recording_duration) and recording_duration > 0,
             "録画の長さが取得できませんでした。録画ファイルを確認してください")
    _require(_is_number(full_clip_end) and full_clip_end > 0,
             "全体録画の情報（Full）が読み取れませんでした")
    duration = float(recording_duration)
    offset = duration - float(full_clip_end)
    end_frame = math.floor(duration * FPS + 1e-9)
    video1 = end_frame / FPS
    if float(f"{video1:.6f}") > video1:
        end_frame -= 1
        video1 = end_frame / FPS
    match1 = video1 - offset
    video0 = max(0.0, offset)
    match0 = video0 - offset
    try:
        sync = Sync(match0=match0, video0=video0,
                    match1=match1, video1=video1)
    except PlanError as e:
        raise PlanError(
            "録画と試合の同期範囲が足りません。"
            "録画が短すぎるか、JSON と録画が合っていない可能性があります"
        ) from e
    anchors = {"match0": sync.match0, "video0": sync.video0,
               "match1": sync.match1, "video1": sync.video1}
    return offset, sync, anchors


def build_export(kill_rows, game_end, *, recording_filename,
                 full_clip_end, offset, app_version=None, match_id=None):
    """AC_MONTAGE_EVENT_EXPORT_V1 dict holding ALL ChampionKills."""
    export = {
        "schema": EXPORT_SCHEMA,
        "complete": True,
        "length": float(game_end),
        "events": [dict(row) for row in kill_rows],
        "identity": EXPORT_IDENTITY,
        "source": "dor.gg",
        "recording_filename": recording_filename,
        "full_clip_end_time": float(full_clip_end),
        "sync_offset_seconds": float(offset),
    }
    if app_version:
        export["app_version"] = app_version
    if match_id is not None:
        export["match_id"] = match_id
    return export


def export_path(recording_path):
    """Generated export location: <recording-stem>.dor-events.json."""
    recording = Path(recording_path)
    return recording.with_name(recording.stem + ".dor-events.json")


def write_export(export, dest):
    """Atomically write the generated export (temp file + replace).

    The original dor.gg JSON files are never rewritten. A destination
    that cannot be written stops loudly; the file is never silently
    placed somewhere else (design 2.1).
    """
    dest = Path(dest)
    if not dest.parent.is_dir():
        raise PlanError("イベントファイルを保存できません。"
                        "フォルダの書き込み権限を確認してください")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(dest.parent),
                prefix=dest.name + ".", suffix=".tmp",
                delete=False) as f:
            tmp = Path(f.name)
            json.dump(export, f, ensure_ascii=False, allow_nan=False)
        os.replace(tmp, dest)
    except (OSError, ValueError) as e:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        raise PlanError("イベントファイルを保存できません。"
                        "フォルダの書き込み権限を確認してください") from e
    return dest


def ensure_capture_allowed(capture_scope):
    """dor path v1 forbids 3D filming (design 0 / 4.3).

    The GUI calls this before any filming approval dialog: anything
    other than capture off stops with the reason.
    """
    if capture_scope in (None, "", "off"):
        return
    raise PlanError(
        "dor.gg JSON経由では3D撮影できません。"
        "撮影する場合はリプレイをスキャンしてください")


def _mark_multikills(kills):
    """Same rule as core.scanner: consecutive kills within 10s."""
    runs = {}
    for kill in kills:
        if kill.role != "kill":
            kill.multikill = 1
            continue
        name = norm(kill.killer)
        previous, run = runs.get(name, (None, 0))
        run = run + 1 if previous is not None and kill.time - previous <= 10.0 else 1
        kill.multikill = run
        runs[name] = (kill.time, run)


def _filename_mismatch_message(recording_name, full_filename):
    """Concrete guidance when recording and JSON names differ."""
    return (f"選んだ録画（{recording_name}）と、JSONが指す全体録画"
            f"（{full_filename}）が違います。"
            "JSONは別の試合のものかもしれません。"
            "同じフォルダで後の試合を録画すると、dor.ggのJSONは"
            "後の試合のものに上書きされます。"
            f"対処：{full_filename} の録画を選ぶか、"
            "選んだ録画と同じ試合のJSON（TotalEvents.json／"
            "ClipEvents.json）を置き直してください")


def _fallback_game_length(basic, full_clip_end, last_kill_time):
    """Match length when GameEnd is missing.

    Prefer basicGameData.gameDuration (the match length dor.gg
    recorded); fall back to the Full clipEndTime (match time when
    recording stopped, so >= the real end in the usual case). A
    candidate shorter than the last kill cannot be the match length.
    Returns (length, source_label) or (None, None).
    """
    duration = basic.get("gameDuration") if isinstance(basic, dict) \
        else None
    if _is_number(duration) and float(duration) >= last_kill_time \
            and float(duration) > 0:
        return float(duration), "basicGameDataの試合時間（gameDuration）"
    if full_clip_end >= last_kill_time and full_clip_end > 0:
        return float(full_clip_end), "全体録画の終了時刻（clipEndTime）"
    return None, None


class DorFlow:
    """Headless state for the dor.gg simple flow (design 2.2).

    Mirrors ReplayFlow's operation surface (selected, filtered_kills,
    is_checked / set_checked, excluded_event_ids, target_side) so the
    GUI kill list and checkbox exclusion can be shared. The recording
    duration is passed in by the caller (ffprobe via media.duration),
    keeping this module pure and unit-testable.
    """

    def __init__(self):
        self.recording_path = None
        self.total_events_path = None
        self.clip_events_path = None
        self.players = []
        self.selected = None
        self.auto_selected = False
        self.include_assists = False
        # fix63 scene scope: "auto" (おまかせ) / "kill" /
        # "kill_assist".  Standalone default stays the
        # legacy kill-only; the GUI sets "auto" at startup.
        self.scene_scope = "kill"
        self.events = []            # all normalized ChampionKill rows
        self.export = None
        self.sync = None
        self.anchors = None
        self.offset = None
        self.recording_duration = None
        self.full_clip_end = None
        self.game_length = None
        self.app_version = None
        self.match_id = None
        self.warnings = []
        self.filename_mismatch = None  # (recording, full) or None
        self.status = ""
        self._checked = {}
        # Clip-folder mode (dor-clip-folder-design.md).
        self.folder_path = None
        self.clips = []
        self.clip_assignments = {}
        self.full_recording_path = None
        self.recorder_name = None

    # -- loading -----------------------------------------------------

    def load(self, recording_path, total_events_path, clip_events_path,
             recording_duration, replay_offsets_path=None,
             folder_path=None, clip_durations=None,
             full_recording_path=None, clips_only=False):
        """Load and validate recording + both JSON files.

        On success the roster, auto-selected target, all-kill export
        dict and sync anchors are ready. Any inconsistency raises
        PlanError and leaves the previous state untouched.
        """
        if recording_path is None or (isinstance(recording_path, str)
                                      and not recording_path.strip()):
            raise PlanError("録画ファイルが指定されていません")
        if not _is_number(recording_duration) or recording_duration <= 0:
            raise PlanError(
                "録画の長さが取得できませんでした。録画ファイルを確認してください")
        if clip_durations is not None and not isinstance(clip_durations, dict):
            raise PlanError("dor.ggクリップ長情報が不正です")
        recording = Path(recording_path)
        total_data = load_dor_json(total_events_path, TOTAL_EVENTS_NAME)
        clip_data = load_dor_json(clip_events_path, CLIP_EVENTS_NAME)
        players, kill_rows, by_id, game_end, warnings = \
            _parse_total_events(total_data)
        (full_filename, full_clip_end, basic, clip_warnings,
         highlights) = _parse_clip_events(clip_data, players, by_id)
        warnings = warnings + clip_warnings
        filename_mismatch = None
        if not clips_only and \
                recording.name.casefold() != full_filename.casefold():
            filename_mismatch = (recording.name, full_filename)
        offset, sync, anchors = compute_sync(recording_duration,
                                             full_clip_end)
        if filename_mismatch is not None:
            # A renamed recording still syncs; a different match
            # usually does not. Only a plausible offset may proceed,
            # and then only with a strong warning plus an explicit
            # confirmation before production (ensure_producible).
            if offset > OFFSET_CONFIRM_BEFORE_SECONDS \
                    or offset < -OFFSET_CONFIRM_AFTER_SECONDS:
                raise PlanError(
                    _filename_mismatch_message(*filename_mismatch)
                    + f"。同期ずれも {offset:+.1f}秒 と大きく、"
                    "同じ試合の組み合わせとは考えられません")
            warnings.append(
                _filename_mismatch_message(*filename_mismatch)
                + f"。同期ずれは {offset:+.2f}秒 で計算は成立する"
                "ため読み込みましたが、制作前に確認が必要です。"
                "録画ファイル名を変えただけならそのまま進めます")
        if game_end is None:
            last_kill_time = max(row["time"] for row in kill_rows)
            game_end, source = _fallback_game_length(
                basic, full_clip_end, last_kill_time)
            if game_end is None:
                raise PlanError(
                    "試合終了までのイベントがなく、試合長も"
                    "分かりませんでした。試合終了後に作られた "
                    "JSON か確認するか、別の試合の録画と JSON を"
                    "選んでください")
            warnings.append(
                "試合終了イベント（GameEnd）がJSONにありません。"
                f"試合長は{source}から {game_end:.1f}秒 として"
                "読み込みました。試合終了直後の場面が入らない"
                "場合があります")
        app_version = basic.get("appVersion")
        app_version = app_version if isinstance(app_version, str) \
            and app_version else None
        if app_version and app_version not in KNOWN_APP_VERSIONS:
            warnings.append(
                f"未確認の dor.gg バージョンです（{app_version}）。"
                "形式検証は通りましたが、同期結果を確認してください")
        match_id = basic.get("matchId")
        match_id = match_id if type(match_id) is int else None
        selected, auto_selected, select_warnings = \
            self._auto_select(players, basic)
        warnings = warnings + select_warnings
        if full_clip_end < game_end:
            warnings.append(
                "録画が試合終了前に終わっています。"
                "録画範囲外のキルはモンタージュに入りません")
        if offset < 0:
            warnings.append(
                "録画開始が試合開始より後です。"
                "録画開始前のキルはモンタージュに入りません")
        export = build_export(
            kill_rows, game_end, recording_filename=recording.name,
            full_clip_end=full_clip_end, offset=offset,
            app_version=app_version, match_id=match_id)
        # Highlight clips (folder mode): resolve each clip's start
        # from ReplayOffsets offsetSec when available.
        offsets = {}
        if replay_offsets_path is not None \
                and Path(replay_offsets_path).is_file():
            try:
                offsets = parse_replay_offsets(load_dor_json(
                    replay_offsets_path, REPLAY_OFFSETS_NAME))
            except PlanError:
                warnings.append(
                    "ReplayOffsets.json を読み取れなかったため、"
                    "クリップ位置は recOffsetSec で計算します"
                    "（約1秒ずれる場合があります）")
        folder = folder_path or str(recording.parent)
        clips = build_clips(highlights, offsets, folder,
                            durations=clip_durations)
        if folder_path is not None:
            if not clips:
                raise PlanError(
                    "このフォルダにハイライトクリップがありません。"
                    "dor.ggの試合フォルダを選んでください")
            if not any(c["file_exists"] for c in clips):
                raise PlanError(
                    "クリップのファイルが見つかりません。"
                    "JSONは別の試合のものかもしれません。"
                    "同じフォルダで後の試合を録画すると、dor.ggの"
                    "JSONは後の試合のものに上書きされます")
            missing = [c["filename"] for c in clips
                       if not c["file_exists"]]
            if missing:
                warnings.append(
                    f"クリップ{len(missing)}本のファイルがありません"
                    f"（{missing[0]} など）。"
                    "その場面は全体録画で補完するか入りません")
            if not offsets:
                warnings.append(
                    "ReplayOffsets.json がないため、クリップ位置は "
                    "recOffsetSec で計算します"
                    "（キル位置が約1秒ずれる場合があります）")
            buffer_clips = 0
            for clip in clips:
                if clip["duration"] is not None and clip["file_exists"]:
                    if clip["sync_basis"] == \
                            "clip_end_minus_duration":
                        buffer_clips += 1
                        continue
                    declared = clip["clip_end"] - \
                        clip.get("declared_start", clip["start_match"])
                    if abs(clip["duration"] - declared) > 1.5:
                        warnings.append(
                            f"クリップ {clip['filename']} の長さが"
                            "JSONの区間と合いません"
                            f"（実長{clip['duration']:.1f}秒／"
                            f"区間{declared:.1f}秒）。"
                            "同期結果を確認してください")
            if buffer_clips:
                warnings.append(
                    f"クリップ{buffer_clips}本は実長がJSON区間より"
                    "長いため、終了時刻から開始位置を計算しました"
                    "（キルはクリップの後半にあります）")
        full_available = full_recording_path is not None or \
            folder_path is None
        assignments = assign_clips(kill_rows, clips, full_available)
        # Commit state only after every check passed.
        self.recording_path = str(recording)
        self.total_events_path = str(total_events_path)
        self.clip_events_path = str(clip_events_path)
        self.players = players
        self.selected = selected
        self.auto_selected = auto_selected
        self.events = kill_rows
        self.export = export
        self.sync = sync
        self.anchors = anchors
        self.offset = offset
        self.recording_duration = float(recording_duration)
        self.full_clip_end = full_clip_end
        self.game_length = game_end
        self.app_version = app_version
        self.match_id = match_id
        self.warnings = warnings
        self.filename_mismatch = filename_mismatch
        self._checked = {}
        self.folder_path = folder_path
        self.clips = clips
        self.clip_assignments = assignments
        self.full_recording_path = full_recording_path
        summoner = basic.get("summonerName")
        self.recorder_name = summoner if isinstance(summoner, str) \
            and summoner else None
        target = f"／対象：{selected.label()}" if selected else ""
        if folder_path is not None:
            usable = sum(1 for c in clips if c["file_exists"])
            self.status = (
                f"dor.ggフォルダを読み込みました：キル{len(kill_rows)}件"
                f"／クリップ{usable}本"
                f"／全体録画{'あり' if full_recording_path else 'なし'}"
                f"{target}")
        else:
            self.status = (f"dor.gg JSONを読み込みました：キル{len(kill_rows)}件"
                           f"／同期ずれ {offset:+.2f}秒{target}")
        return self

    def load_folder(self, folder_path, duration_probe):
        """Load a dor.gg match folder (clip mode entry point).

        Auto-detects TotalEvents/ClipEvents/ReplayOffsets, the full
        recording (Full entry name) and DOR clips by exact filename.
        duration_probe(path) -> seconds is injected (ffprobe in the
        GUI).  The full recording is optional: without it, clip
        footage alone carries the production and the sync anchors
        become the identity over the match length.
        """
        if folder_path is None or (isinstance(folder_path, str)
                                   and not folder_path.strip()):
            raise PlanError("dor.ggの試合フォルダを選んでください")
        if not callable(duration_probe):
            raise PlanError("録画の長さを確認する方法が不正です")
        folder = Path(folder_path)
        if not folder.is_dir():
            raise PlanError(
                "dor.ggの試合フォルダを選んでください")
        total_path = folder / TOTAL_EVENTS_NAME
        clip_path = folder / CLIP_EVENTS_NAME
        for path in (total_path, clip_path):
            if not path.is_file():
                raise PlanError(
                    f"{path.name} がこのフォルダにありません。"
                    "dor.ggの試合フォルダ（TotalEvents.json と "
                    "ClipEvents.json があるフォルダ）を選んでください")
        total_data = load_dor_json(total_path, TOTAL_EVENTS_NAME)
        clip_data = load_dor_json(clip_path, CLIP_EVENTS_NAME)
        players, kill_rows, by_id, _end, _w = \
            _parse_total_events(total_data)
        (full_filename, _full_end, _basic, _cw,
         highlights) = _parse_clip_events(clip_data, players, by_id)
        full_path = safe_folder_path(folder, full_filename)
        full_available = full_path.is_file()
        clip_durations = {}
        for filename, *_rest in highlights:
            candidate = safe_folder_path(folder, filename)
            if candidate.is_file():
                try:
                    clip_durations[filename] = float(
                        duration_probe(candidate))
                except Exception:
                    pass  # length check is advisory only
        if full_available:
            recording = full_path
            duration = duration_probe(recording)
            return self.load(
                recording, total_path, clip_path, duration,
                replay_offsets_path=folder / REPLAY_OFFSETS_NAME,
                folder_path=str(folder),
                clip_durations=clip_durations,
                full_recording_path=str(full_path))
        # No full recording: clips only.  Anchor the virtual
        # timeline on the first existing clip; prepare() rebuilds
        # the plan on match time from the clip spec.
        existing = [safe_folder_path(folder, name)
                    for name, *_r in highlights
                    if safe_folder_path(folder, name).is_file()]
        if not existing:
            raise PlanError(
                "全体録画もクリップも見つかりません。"
                "JSONは別の試合のものかもしれません。"
                "同じフォルダで後の試合を録画すると、dor.ggのJSONは"
                "後の試合のものに上書きされます")
        recording = existing[0]
        duration = duration_probe(recording)
        flow = self.load(
            recording, total_path, clip_path, duration,
            replay_offsets_path=folder / REPLAY_OFFSETS_NAME,
            folder_path=str(folder),
            clip_durations=clip_durations,
            full_recording_path=None, clips_only=True)
        # Identity sync over the match: kill range checks and the
        # plan use match time directly in clip mode.
        game_length = flow.game_length or duration
        flow.offset = 0.0
        flow.sync = Sync(match0=0.0, video0=0.0,
                         match1=float(game_length),
                         video1=float(game_length))
        flow.anchors = {"match0": 0.0, "video0": 0.0,
                        "match1": float(game_length),
                        "video1": float(game_length)}
        flow.filename_mismatch = None
        flow.warnings = [w for w in flow.warnings
                         if "全体録画" not in w or "補完" in w]
        return flow

    def clip_status(self, event_id):
        """(state, Japanese label) for one kill in folder mode."""
        row = self.clip_assignments.get(event_id)
        if row is None:
            return None, ""
        return row["state"], clip_status_label(row["state"])

    def clip_spec(self):
        """project["dor_clips"] spec for prepare(), or None."""
        if self.folder_path is None or not self.clips:
            return None
        full = None
        if self.full_recording_path:
            full = {
                "path": self.full_recording_path,
                "offset": float(self.offset or 0.0),
                "match_lo": float(self.sync.match0) if self.sync else 0.0,
                "match_hi": float(self.sync.match1) if self.sync
                else float(self.game_length or 0.0),
            }
        return {
            "folder": self.folder_path,
            "game_length": float(self.game_length or 0.0),
            "clips": [dict(c) for c in self.clips],
            "full": full,
            "assignments": {str(k): dict(v) for k, v
                            in self.clip_assignments.items()},
        }

    def load_from_recording(self, recording_path, recording_duration):
        """Load with TotalEvents/ClipEvents auto-detected beside it."""
        if recording_path is None or (isinstance(recording_path, str)
                                      and not recording_path.strip()):
            raise PlanError("録画ファイルが指定されていません")
        recording = Path(recording_path)
        return self.load(
            recording,
            recording.with_name(TOTAL_EVENTS_NAME),
            recording.with_name(CLIP_EVENTS_NAME),
            recording_duration)

    @staticmethod
    def _auto_select(players, basic):
        """basicGameData -> (player, auto_selected, warnings).

        fix65: a summonerName/champion that does not line up with the
        roster no longer stops the load (name-only summonerName,
        case differences and localized champion names are format
        differences, not proof of another match -- the highlight
        cross-check in _parse_clip_events decides that).  The
        summoner identity wins over the champion spelling; when the
        summoner is not in the roster at all, nobody is auto-selected
        and the user picks the target by hand.
        """
        summoner = basic.get("summonerName")
        champion = basic.get("champion")
        if not isinstance(summoner, str) or not summoner.strip():
            return None, False, []
        summoner = summoner.strip()
        for player in players:
            if norm(summoner) in (norm(player.riot_id),
                                  norm(player.name)):
                warnings = []
                if isinstance(champion, str) and champion \
                        and _player_norm(champion) \
                        != _player_norm(player.champion):
                    warnings.append(
                        f"basicGameData のチャンピオン（{champion}）が"
                        f"選手一覧の {player.champion} と違います。"
                        f"対象は {player.label()} として読み込みました")
                return player, True, warnings
        return None, False, [
            f"basicGameData の録画者（{summoner}）が選手一覧に"
            "いませんでした。対象の自動選択はしませんでした。"
            "対象を手で選んでください。別試合の JSON が混ざって"
            "いる場合は、同じ試合のフォルダを選び直してください"]

    # -- target / kill list ------------------------------------------

    def select_player(self, player):
        """Select a target; returns the aliases text for the GUI field.

        Re-selecting resets the kill checkboxes (all checked), like
        ReplayFlow. The export holds all kills, so it is not rebuilt.
        """
        self.selected = player
        self.auto_selected = False
        self._checked = {}
        if player is None:
            return ""
        return ", ".join(player.display_aliases())

    def player_aliases(self):
        """project["player_aliases"]: tag-less name and name#tag only."""
        if self.selected is None:
            return []
        return self.selected.display_aliases()

    def aliases_text(self):
        return ", ".join(self.player_aliases())

    def target_side(self):
        if self.selected is None:
            return None
        return "BLUE" if self.selected.team == "ORDER" else "RED"

    def set_include_assists(self, include):
        # Legacy explicit toggle: on = kill+assist, off =
        # kill only.  The GUI's おまかせ goes through
        # set_scene_scope() instead.
        self.include_assists = bool(include)
        self.scene_scope = "kill_assist" if include else "kill"

    def set_scene_scope(self, scope):
        """fix63 場面の選び方 for the kill list.

        "auto" (おまかせ) lists assist scenes too so they can
        be unchecked/excluded; whether an assist scene is
        actually adopted is the planner's target-duration
        decision.  "kill" hides assists; "kill_assist" lists
        (and adopts) them all.
        """
        if scope not in ("auto", "kill", "kill_assist"):
            raise PlanError(
                "場面の選び方は auto（おまかせ）/ kill（キルだけ）/ "
                "kill_assist（キル＋アシスト）のいずれかです")
        self.scene_scope = scope
        self.include_assists = scope != "kill"

    def filtered_kills(self):
        """The selected player's kills (and assists when enabled).

        Out-of-recording-range kills stay in the list so the GUI can
        mark them; impacts() drops them from the plan and
        out_of_range_kills() counts them for the warning display.
        A target with no kills fails loudly with the player's name.
        """
        if self.selected is None or not self.events:
            return []
        names = self.selected.aliases()
        kills = []
        for row in self.events:
            if norm(row["killer"]) in names:
                role = "kill"
            elif any(norm(a) in names for a in row["assisters"]):
                role = "assist"
            else:
                continue
            if role == "assist" and not self.include_assists:
                continue
            kills.append(Kill(row["event_id"], row["time"], row["killer"],
                              row["victim"], list(row["assisters"]),
                              role=role))
        kills.sort(key=lambda k: k.time)
        if not kills:
            if self.include_assists:
                raise PlanError(
                    f"{self.selected.name}のキル／アシストがこの試合に"
                    "ありませんでした。別の対象を選んでください")
            raise PlanError(
                f"{self.selected.name}のキルがこの試合にありませんでした。"
                "別の対象を選ぶか、アシストも含めてください")
        _mark_multikills(kills)
        return kills

    def is_in_recording_range(self, kill):
        return self.sync is not None \
            and self.sync.match0 <= kill.time <= self.sync.match1

    def out_of_range_kills(self):
        try:
            kills = self.filtered_kills()
        except PlanError:
            return []
        return [k for k in kills if not self.is_in_recording_range(k)]

    def is_checked(self, event_id):
        return self._checked.get(event_id, True)

    def set_checked(self, event_id, checked):
        self._checked[event_id] = bool(checked)

    def checked_kills(self):
        return [k for k in self.filtered_kills()
                if self.is_checked(k.event_id)]

    def excluded_event_ids(self):
        """Unchecked event ids for produce()/prepare() exclusion.

        The generated export itself stays the full match set.
        """
        if self.selected is None or not self.events:
            return []
        try:
            kills = self.filtered_kills()
        except PlanError:
            return []
        return [k.event_id for k in kills if not self.is_checked(k.event_id)]

    # -- production hand-over ----------------------------------------

    @property
    def needs_offset_confirmation(self):
        """Extreme offset: GUI must confirm before producing (1.6)."""
        return self.offset is not None and (
            self.offset > OFFSET_CONFIRM_BEFORE_SECONDS
            or self.offset < -OFFSET_CONFIRM_AFTER_SECONDS)

    @property
    def needs_filename_confirmation(self):
        """Recording/JSON name mismatch: GUI must confirm the pair
        really is the same match before producing."""
        return self.filename_mismatch is not None

    def sync_project_fields(self):
        """project fragment: sync anchors + sync_method="DOR_JSON"."""
        if self.anchors is None:
            raise PlanError("dor.gg JSONがまだ読み込まれていません")
        return {"sync": dict(self.anchors), "sync_method": SYNC_METHOD}

    def ensure_capture_allowed(self, capture_scope):
        ensure_capture_allowed(capture_scope)

    def ensure_producible(self, offset_confirmed=False,
                          filename_confirmed=False):
        """Pre-production checks the GUI runs before starting.

        Stops when nothing is loaded, no target is selected, an extreme
        offset was not confirmed, or no checked target kill/assist
        remains inside the recording range. Returns warning strings
        (base warnings plus out-of-range kill counts) for display.
        """
        if self.export is None or self.sync is None:
            raise PlanError("dor.gg JSONがまだ読み込まれていません")
        if self.selected is None:
            raise PlanError("対象を1人選んでください")
        if self.needs_offset_confirmation and not offset_confirmed:
            raise PlanError(
                f"録画と試合のずれが大きいです（{self.offset:+.1f}秒）。"
                "同じ試合の録画と JSON か確認してください")
        if self.needs_filename_confirmation and not filename_confirmed:
            raise PlanError(
                _filename_mismatch_message(*self.filename_mismatch)
                + "。同じ試合だと確認できたら制作を続けてください")
        kills = self.filtered_kills()
        in_range = [k for k in kills if self.is_in_recording_range(k)]
        if not in_range:
            raise PlanError(
                "対象のキルが録画範囲内にありません。"
                "別の対象を選ぶか、録画を確認してください")
        if not any(self.is_checked(k.event_id) for k in in_range):
            raise PlanError(
                "キルを除外した結果、対象のキルが残りませんでした。"
                "キル一覧でチェックを入れたキルがあるか確認してください")
        warnings = list(self.warnings)
        outside = len(kills) - len(in_range)
        if outside:
            warnings.append(
                f"録画範囲外のキル／アシスト{outside}件は入りません")
        return warnings
