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

Failure policy (design section 5): never guess. Inconsistent JSON and
duplicate tag-less player names raise PlanError with a clear Japanese
reason and the next action to take. Recoverable oddities are warnings:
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
_PAIR_MISMATCH = ("ClipEvents.json と TotalEvents.json が"
                  "同じ試合のものか確認してください")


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


def _parse_clip_events(data, players, events_by_id):
    """Validate ClipEvents.json against the roster and total events.

    Returns (full_filename, full_clip_end, basic_game_data, warnings).
    Highlight eventData is cross-checked but never used as the source
    of truth (design section 5: assist lists there can be incomplete).
    """
    _require(isinstance(data, dict),
             "ClipEvents.json を読み取れませんでした。"
             "dor.gg の試合フォルダのファイルか確認してください")
    by_name = {norm(p.name): p for p in players}
    full_entries = []
    highlights = []
    for filename, entry in data.items():
        if filename == "basicGameData":
            continue
        _require(isinstance(filename, str) and isinstance(entry, dict)
                 and isinstance(entry.get("clipData"), dict),
                 _PAIR_MISMATCH)
        clip = entry["clipData"]
        event_type = clip.get("eventType")
        clip_end = clip.get("clipEndTime")
        _require(isinstance(event_type, str) and event_type
                 and _is_number(clip_end) and clip_end > 0,
                 _PAIR_MISMATCH)
        if event_type == "Full":
            full_entries.append((filename, float(clip_end)))
        else:
            rec_offset = clip.get("recOffsetSec")
            _require(_is_number(rec_offset) and 0 <= rec_offset <= clip_end,
                     _PAIR_MISMATCH)
            event_data = entry.get("eventData", [])
            _require(isinstance(event_data, list), _PAIR_MISMATCH)
            highlights.append((filename, float(rec_offset),
                               float(clip_end), event_data))
    _require(bool(full_entries),
             "全体録画の情報（Full）が見つかりません")
    _require(len(full_entries) == 1,
             "全体録画の情報（Full）が複数あります")
    full_filename, full_clip_end = full_entries[0]
    warnings = []
    if highlights:
        last_highlight_end = max(h[2] for h in highlights)
        _require(full_clip_end + 1.0 >= last_highlight_end, _PAIR_MISMATCH)
    for _filename, rec_offset, clip_end, event_data in highlights:
        for raw in event_data:
            _require(isinstance(raw, dict), _PAIR_MISMATCH)
            event_id = raw.get("EventID")
            total = events_by_id.get(event_id) if type(event_id) is int else None
            _require(total is not None, _PAIR_MISMATCH)
            _require(raw.get("EventName") == total.get("EventName")
                     and _is_number(raw.get("EventTime"))
                     and abs(float(raw["EventTime"])
                             - float(total["EventTime"])) <= 0.01
                     and rec_offset - 0.01 <= float(raw["EventTime"])
                     <= clip_end + 0.01,
                     _PAIR_MISMATCH)
            if total.get("EventName") == "ChampionKill":
                # Clip participants are champion names; they must match
                # the champions of the total-event participants.
                for clip_key, total_key in (("KillerName", "KillerName"),
                                            ("VictimName", "VictimName")):
                    champion = raw.get(clip_key)
                    player = by_name.get(norm(total.get(total_key, "")))
                    _require(player is not None
                             and isinstance(champion, str)
                             and _player_norm(champion)
                             == _player_norm(player.champion),
                             _PAIR_MISMATCH)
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
    basic = data.get("basicGameData")
    if basic is not None:
        _require(isinstance(basic, dict), _PAIR_MISMATCH)
    return full_filename, full_clip_end, basic or {}, warnings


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

    # -- loading -----------------------------------------------------

    def load(self, recording_path, total_events_path, clip_events_path,
             recording_duration):
        """Load and validate recording + both JSON files.

        On success the roster, auto-selected target, all-kill export
        dict and sync anchors are ready. Any inconsistency raises
        PlanError and leaves the previous state untouched.
        """
        recording = Path(recording_path)
        total_data = load_dor_json(total_events_path, TOTAL_EVENTS_NAME)
        clip_data = load_dor_json(clip_events_path, CLIP_EVENTS_NAME)
        players, kill_rows, by_id, game_end, warnings = \
            _parse_total_events(total_data)
        full_filename, full_clip_end, basic, clip_warnings = \
            _parse_clip_events(clip_data, players, by_id)
        warnings = warnings + clip_warnings
        filename_mismatch = None
        if recording.name.casefold() != full_filename.casefold():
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
        selected, auto_selected = self._auto_select(players, basic)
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
        target = f"／対象：{selected.label()}" if selected else ""
        self.status = (f"dor.gg JSONを読み込みました：キル{len(kill_rows)}件"
                       f"／同期ずれ {offset:+.2f}秒{target}")
        return self

    def load_from_recording(self, recording_path, recording_duration):
        """Load with TotalEvents/ClipEvents auto-detected beside it."""
        recording = Path(recording_path)
        return self.load(
            recording,
            recording.with_name(TOTAL_EVENTS_NAME),
            recording.with_name(CLIP_EVENTS_NAME),
            recording_duration)

    @staticmethod
    def _auto_select(players, basic):
        """basicGameData -> (player, True), or (None, False).

        A summonerName/champion that contradicts the roster means the
        JSON pair is probably from different matches: stop instead of
        merely giving up auto-selection (design 2.3).
        """
        summoner = basic.get("summonerName")
        champion = basic.get("champion")
        if not isinstance(summoner, str) or not summoner:
            return None, False
        for player in players:
            if player.riot_id == summoner:
                if isinstance(champion, str) and champion \
                        and _player_norm(champion) \
                        != _player_norm(player.champion):
                    raise PlanError(_PAIR_MISMATCH)
                if isinstance(champion, str) and champion:
                    return player, True
                return None, False
        raise PlanError(_PAIR_MISMATCH)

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
        self.include_assists = bool(include)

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
