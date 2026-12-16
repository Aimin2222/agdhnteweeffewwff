"""Kill-time -> source-position mapping and duplicate-shot guards.

The method for reading DOR folders (``ClipEvents.json`` / ``ReplayOffsets.json``
/ ``TotalEvents.json``, ``matchDetail.json``, ``dataset/*.meta.json``,
``*.dor-events.json`` / ``*.combined-events.json`` and the clip/full mp4s)
was derived from the existing LoL AutoCine main application's
``montage_studio/dor_clips.py`` and ``dor_flow.py`` (read-only reference),
then verified against the actual 2026-12-10 12_54 DOR material:

* a DOR clip's frame at local ``t`` matches the full recording at
  ``recOffsetSec + t`` (and ``recOffsetSec`` matches
  ``(ReplayOffsets.v0Ns - meta.video_start_ts_ns) / 1e9``),
* ``TotalEvents.json`` ``EventTime`` matches that same position in the full
  recording (offset 0 in this material), and
* ClipEvents basicGameData gameId/riotUuid match matchDetail.json exactly.

No code is imported or copied from the main application.  Everything here is
pure stdlib so it can be unit-tested without ffmpeg or the rest of the app.

Folder-wide loading policy (TASK_TWOVIEW):
* A folder input or an mp4 inside a folder both resolve to the parent folder.
* Event truth priority: TotalEvents.json > *.combined-events.json >
  *.dor-events.json.  PlayerPuuidMap is ignored.
* Target player / gameId checks are exact-match only.  A mismatch means the
  folder may belong to another match, so the DOR metadata is NOT used and the
  caller falls back to the legacy path with an explicit reason.
* Missing/corrupt JSON never raises: the reason is recorded in ``warnings``
  and ``json_status`` and the legacy path (recording offset 0) is used.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

DOR_FULL_TYPES = ("full",)
DOR_KILL_EVENTS = ("CHAMPIONKILL", "CHAMPION_KILL")
_DOR_JSON_NAMES = ("ClipEvents.json", "ReplayOffsets.json",
                   "TotalEvents.json")
_EXPORT_SCHEMA = "AC_MONTAGE_EVENT_EXPORT_V1"
_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
               ".mpg", ".mpeg", ".wmv")
_MAX_JSON = 8 * 1024 * 1024


class KillMappingError(ValueError):
    """A kill time cannot be mapped to a real source position."""


def _finite(value, default=None):
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if math.isfinite(out) else default


def _norm_path(path):
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))
    except (OSError, ValueError, TypeError):
        return str(path).lower()


def _read_json(path, max_bytes=_MAX_JSON):
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size > max_bytes:
            return None
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return None


def _read_json_status(path, max_bytes=_MAX_JSON):
    """Return (data, status, reason).  status: ok/missing/corrupt/too_large."""
    try:
        p = Path(path)
        if not p.is_file():
            return None, "missing", None
        size = p.stat().st_size
        if size > max_bytes:
            return None, "too_large", (
                f"{p.name} が大きすぎます ({size} bytes > {max_bytes})")
    except (OSError, ValueError, TypeError) as exc:
        return None, "corrupt", f"{Path(str(path)).name} を読めません: " \
            f"{type(exc).__name__}: {exc}"
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data, "ok", None
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        return None, "corrupt", (
            f"{Path(str(path)).name} が壊れています: "
            f"{type(exc).__name__}: {str(exc)[:160]}")


def _safe_entry_name(name):
    """A ClipEvents.json key must be a plain file name inside the folder."""
    if not isinstance(name, str) or not name.strip():
        return False
    if (name != name.strip() or name in (".", "..")
            or "/" in name or "\\" in name or "\x00" in name
            or any(ord(ch) < 0x20 for ch in name)
            or (len(name) >= 2 and name[1] == ":")):
        return False
    return True


def _exact_id(value):
    """Exact match key for gameId / matchId.  No fuzzy/prefix matching."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, str):
        text = value.strip()
        return text if text else None
    return None


def _coerce_event_id(value):
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _video_files(folder):
    out = []
    try:
        entries = list(Path(folder).iterdir())
    except (OSError, ValueError, TypeError):
        return out
    for p in entries:
        try:
            if p.is_file() and p.suffix.lower() in _VIDEO_EXTS:
                out.append(p)
        except OSError:
            continue
    return out


def _resolve_folder(video_path):
    """Folder for a DOR input: directory itself, or the parent of a file."""
    if not video_path:
        return None
    try:
        p = Path(str(video_path))
        if p.is_dir():
            return p
        if p.parent.is_dir():
            return p.parent
    except (OSError, ValueError, TypeError):
        return None
    # Path may not exist (tests / stale path): fall back to lexical parent.
    try:
        parent = Path(str(video_path)).parent
        if str(parent):
            return parent
    except (OSError, ValueError, TypeError):
        pass
    return None


def find_dor_folder(video_path):
    """Return the DOR folder containing ``video_path`` when metadata exists.

    ``video_path`` may be either the folder itself or a file inside it.
    """
    folder = _resolve_folder(video_path)
    if folder is None:
        return None
    for name in _DOR_JSON_NAMES:
        try:
            if (folder / name).is_file():
                return folder
        except OSError:
            continue
    try:
        for pattern in ("*.dor-events.json", "*.combined-events.json",
                        "matchDetail.json"):
            if any(folder.glob(pattern)):
                return folder
    except OSError:
        pass
    return None


def _pick_meta(folder, full_name):
    dataset = folder / "dataset"
    candidates = []
    try:
        if dataset.is_dir():
            candidates = sorted(dataset.glob("*.meta.json"))
    except OSError:
        candidates = []
    if not candidates:
        return {}
    if full_name:
        stem = Path(str(full_name)).stem
        for p in candidates:
            if p.name == stem + ".meta.json":
                data = _read_json(p)
                return data if isinstance(data, dict) else {}
    data = _read_json(candidates[0])
    return data if isinstance(data, dict) else {}


def _pick_full_recording(folder, clip_events, full_names, meta):
    # 1) The Full entry named by ClipEvents.json
    for name in full_names:
        if not _safe_entry_name(name):
            continue
        p = folder / name
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    # 2) dataset meta id (e.g. "2026-12-10 12-54-34.meta.json")
    meta_id = meta.get("id") if isinstance(meta, dict) else None
    if isinstance(meta_id, str) and meta_id.strip():
        p = folder / (meta_id.strip() + ".mp4")
        try:
            if p.is_file():
                return p
        except OSError:
            pass
    # 3) Largest local mp4 that is not a DOR clip / highlight.
    known = {str(k).lower() for k in clip_events
             if isinstance(k, str)} if isinstance(clip_events, dict) else set()
    best = None
    best_size = -1
    for p in _video_files(folder):
        try:
            low = p.name.lower()
            if low in known or "highlight" in low or low.startswith("dor "):
                continue
            size = p.stat().st_size
            if size > best_size:
                best, best_size = p, size
        except OSError:
            continue
    return best


def _meta_start_ns(meta):
    if not isinstance(meta, dict):
        return None
    for key in ("video_start_ts_ns",):
        val = _finite(meta.get(key))
        if val is not None:
            return val
    return None


def _parse_total_events_raw(total):
    """Return (events, all_by_id, raw_rows) from TotalEvents.json data."""
    events = []
    all_by_id = {}
    raw_rows = total.get("totalEvents") if isinstance(total, dict) else None
    if not isinstance(raw_rows, list):
        return events, all_by_id, []
    for e in raw_rows:
        if not isinstance(e, dict):
            continue
        eid = _coerce_event_id(e.get("EventID"))
        if eid is not None:
            all_by_id[eid] = e
        kind = str(e.get("EventName") or e.get("type") or "").upper()
        if kind not in DOR_KILL_EVENTS:
            continue
        t = _finite(e.get("EventTime"))
        if t is None:
            t = _finite(e.get("time"))
        if t is None or t < 0:
            continue
        assists = e.get("Assisters")
        if not isinstance(assists, (list, tuple)):
            assists = e.get("assists")
        if not isinstance(assists, (list, tuple)):
            assists = []
        events.append({
            "time": round(t, 3),
            "killer": e.get("KillerName") or e.get("killer"),
            "victim": e.get("VictimName") or e.get("victim"),
            "assists": list(assists),
            "event_id": e.get("EventID"),
        })
    events.sort(key=lambda x: x["time"])
    return events, all_by_id, raw_rows


def _parse_event_export(path):
    """Parse *.dor-events.json / *.combined-events.json (AC export)."""
    data, status, reason = _read_json_status(path)
    if status != "ok":
        return None, status, reason
    if not isinstance(data, dict):
        return None, "corrupt", f"{Path(path).name} の形式が不正です"
    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        return None, "corrupt", (
            f"{Path(path).name} に events リストがありません")
    schema = data.get("schema")
    if schema is not None and schema != _EXPORT_SCHEMA:
        return None, "corrupt", (
            f"{Path(path).name} の schema が未対応です ({schema!r})")
    events = []
    for e in raw_events:
        if not isinstance(e, dict):
            continue
        t = _finite(e.get("time"))
        if t is None or t < 0:
            continue
        assists = e.get("assisters")
        if not isinstance(assists, (list, tuple)):
            assists = []
        events.append({
            "time": round(t, 3),
            "killer": e.get("killer"),
            "victim": e.get("victim"),
            "assists": list(assists),
            "event_id": _coerce_event_id(e.get("event_id")),
        })
    events.sort(key=lambda x: x["time"])
    return {
        "name": Path(path).name,
        "events": events,
        "match_id": _exact_id(data.get("match_id")),
        "recording_filename": data.get("recording_filename"),
        "full_clip_end_time": _finite(data.get("full_clip_end_time")),
        "sync_offset_seconds": _finite(data.get("sync_offset_seconds")),
        "identity": data.get("identity"),
        "source": data.get("source"),
        "same_match_verification": data.get("same_match_verification"),
        "raw": data,
    }, "ok", None


def _load_match_detail(folder):
    path = folder / "matchDetail.json"
    data, status, reason = _read_json_status(path)
    if status != "ok":
        return None, status, reason
    if not isinstance(data, dict):
        return None, "corrupt", "matchDetail.json の形式が不正です"
    md = data.get("matchDetail")
    if not isinstance(md, dict):
        return None, "corrupt", "matchDetail.json に matchDetail がありません"
    game_id = _exact_id(md.get("gameId"))
    names, puuids = set(), set()
    pi = md.get("participantIdentities")
    if isinstance(pi, list):
        for row in pi:
            if not isinstance(row, dict):
                continue
            player = row.get("player")
            if not isinstance(player, dict):
                continue
            gn = player.get("gameName")
            tl = player.get("tagLine")
            if isinstance(gn, str) and gn.strip():
                if isinstance(tl, str) and tl.strip():
                    names.add(f"{gn}#{tl}")
                names.add(gn)
            sn = player.get("summonerName")
            if isinstance(sn, str) and sn.strip():
                names.add(sn)
            puuid = player.get("puuid")
            if isinstance(puuid, str) and puuid.strip():
                puuids.add(puuid)
    return {
        "game_id": game_id,
        "identity_names": names,
        "identity_puuids": puuids,
        "raw_keys": sorted(md.keys()),
    }, "ok", None


def _validate_identity(basic, roster, match_detail):
    """Return (warnings, target_player, rejected_reason)."""
    warnings = []
    target = {}
    if isinstance(basic, dict):
        sn = basic.get("summonerName")
        if isinstance(sn, str) and sn.strip():
            target["summoner_name"] = sn
        champ = basic.get("champion")
        if isinstance(champ, str) and champ.strip():
            target["champion"] = champ
        mid = _exact_id(basic.get("matchId"))
        if mid is not None:
            target["match_id"] = mid
        target["has_riot_uuid"] = bool(basic.get("riotUuid"))
    if isinstance(match_detail, dict):
        target["game_id"] = match_detail.get("game_id")
    # gameId exact match between basicGameData and matchDetail.
    basic_mid = _exact_id((basic or {}).get("matchId")) \
        if isinstance(basic, dict) else None
    md_gid = match_detail.get("game_id") \
        if isinstance(match_detail, dict) else None
    if basic_mid is not None and md_gid is not None \
            and basic_mid != md_gid:
        return warnings, target, (
            "basicGameData.matchId と matchDetail.gameId が完全一致しません"
            f"（{basic_mid} != {md_gid}）。別試合の可能性があるため "
            "DORメタデータを使用しません")
    # Target player exact match against matchDetail identities / roster.
    if isinstance(basic, dict):
        sn = basic.get("summonerName")
        sn = sn if isinstance(sn, str) and sn.strip() else None
        riot = basic.get("riotUuid")
        riot = riot if isinstance(riot, str) and riot.strip() else None
        md_names = (match_detail.get("identity_names")
                    if isinstance(match_detail, dict) else None)
        md_puuids = (match_detail.get("identity_puuids")
                     if isinstance(match_detail, dict) else None)
        if sn or riot:
            matched = False
            if sn and isinstance(md_names, set) and sn in md_names:
                matched = True
            if riot and isinstance(md_puuids, set) and riot in md_puuids:
                matched = True
            if (sn and isinstance(roster, dict)
                    and sn in _roster_keys(roster)):
                matched = True
            if isinstance(md_names, set) and md_names and not matched:
                return warnings, target, (
                    "basicGameData の対象プレイヤーが matchDetail.json と"
                    "完全一致しません。別試合の可能性があるため "
                    "DORメタデータを使用しません")
            if not matched and isinstance(roster, dict) \
                    and _roster_keys(roster) and not (
                        isinstance(md_names, set) and md_names):
                return warnings, target, (
                    "basicGameData の対象プレイヤーが TotalEvents.json の"
                    "選手一覧と完全一致しません。別試合の可能性があるため "
                    "DORメタデータを使用しません")
            target["identity_verified"] = bool(matched)
    return warnings, target, None


def _roster_keys(roster):
    keys = set()
    if not isinstance(roster, dict):
        return keys
    for team in ("ORDER", "CHAOS"):
        members = roster.get(team)
        if isinstance(members, dict):
            for k in members.keys():
                if isinstance(k, str):
                    keys.add(k)
    return keys


def load_dor_context(source_path, probe_fn=None):
    """Inspect ``source_path`` (folder OR mp4) for DOR mapping metadata.

    Returns a dict with ``kind`` = ``"dor"`` or ``"plain"``.  No exception is
    raised for malformed/missing JSON: the caller gets warnings and a concrete
    reason when mapping is impossible.
    """
    source = str(source_path) if source_path else ""
    warnings = []
    folder = _resolve_folder(source) if source else None
    json_status = {}
    if folder is None:
        return {
            "kind": "plain", "folder": None, "source_path": source,
            "full": None, "clips": {}, "events": [], "warnings": [],
            "json_status": json_status, "reason": "source path invalid",
            "target_player": {}, "media": {},
        }
    is_dir_input = False
    try:
        is_dir_input = Path(source).is_dir()
    except (OSError, ValueError, TypeError):
        is_dir_input = False
    # Read the three primary DOR JSON files with explicit status.
    loaded = {}
    for name in _DOR_JSON_NAMES:
        data, status, reason = _read_json_status(folder / name)
        json_status[name] = status
        if status == "corrupt" or status == "too_large":
            warnings.append(reason or f"{name} を読めません")
        loaded[name] = data if status == "ok" else None

    clip_events = loaded["ClipEvents.json"]
    offsets = loaded["ReplayOffsets.json"]
    total = loaded["TotalEvents.json"]
    if clip_events is not None and not isinstance(clip_events, dict):
        warnings.append("ClipEvents.json の形式が不正")
        json_status["ClipEvents.json"] = "corrupt"
        clip_events = None
    if offsets is not None and not isinstance(offsets, dict):
        warnings.append("ReplayOffsets.json の形式が不正")
        json_status["ReplayOffsets.json"] = "corrupt"
        offsets = None
    if total is not None and not isinstance(total, dict):
        warnings.append("TotalEvents.json の形式が不正")
        json_status["TotalEvents.json"] = "corrupt"
        total = None
    clip_events = clip_events or {}
    offsets = offsets or {}
    total = total or {}

    # matchDetail.json (target player / gameId exact check).
    match_detail, md_status, md_reason = _load_match_detail(folder)
    json_status["matchDetail.json"] = md_status
    if md_status in ("corrupt", "too_large") and md_reason:
        warnings.append(md_reason)

    # External export files (*.combined-events.json / *.dor-events.json).
    export_files = []
    try:
        for p in sorted(folder.glob("*.combined-events.json")):
            export_files.append(p)
        for p in sorted(folder.glob("*.dor-events.json")):
            export_files.append(p)
    except OSError:
        export_files = []
    exports = []
    for p in export_files:
        doc, status, reason = _parse_event_export(p)
        if status != "ok":
            if status in ("corrupt", "too_large") and reason:
                warnings.append(reason)
            continue
        exports.append(doc)

    # Media inventory: clip mp4s, full recording candidate, all videos.
    video_files = _video_files(folder)
    full_entries = []
    if isinstance(clip_events, dict):
        for key, val in clip_events.items():
            if not isinstance(val, dict):
                continue
            cd = val.get("clipData")
            if not isinstance(cd, dict):
                continue
            etype = str(cd.get("eventType") or "").strip().lower()
            if etype in DOR_FULL_TYPES and _safe_entry_name(key):
                full_end = _finite(cd.get("clipEndTime"), 0.0) or 0.0
                full_entries.append((full_end, str(key)))
    if len(full_entries) > 1:
        full_entries.sort(key=lambda x: x[0], reverse=True)
        full_names = [n for _e, n in full_entries]
        warnings.append(
            "ClipEvents.json に Full エントリが複数あります。"
            f"clipEndTime 最大の {full_names[0]} を使用します")
    else:
        full_names = [n for _e, n in full_entries]
    meta = _pick_meta(folder, full_names[0] if full_names else None)
    meta_start_ns = _meta_start_ns(meta)

    primary_ok = any(
        json_status.get(name) == "ok"
        for name in _DOR_JSON_NAMES)
    # ``matchDetail.json`` alone cannot map recording positions; require at
    # least one primary DOR JSON (ClipEvents/ReplayOffsets/TotalEvents) or a
    # usable event export.  Missing/corrupt files therefore fall back with a
    # concrete reason instead of half-loading a folder.
    any_dor_signal = bool(primary_ok or exports)
    if not any_dor_signal:
        # No usable DOR metadata: describe why and fall back to legacy.
        missing = [n for n in _DOR_JSON_NAMES
                   if json_status.get(n, "missing") == "missing"]
        corrupt = [n for n, st in json_status.items()
                   if st in ("corrupt", "too_large")]
        if missing and not corrupt:
            warnings.append(
                "DORメタデータ (ClipEvents/ReplayOffsets/TotalEvents) が"
                f"見つかりません: {folder} "
                f"(missing={', '.join(missing)})")
        elif corrupt:
            warnings.append(
                "DORメタデータのJSONが壊れているため従来経路に"
                f"フォールバックします: {', '.join(corrupt)}")
        elif not warnings:
            warnings.append(
                "DORメタデータが見つかりません: "
                f"{folder}")
        warnings.append(
            "従来経路 (recording offset 0) にフォールバックします"
            + (f"（フォルダー内の動画 {len(video_files)} 件を確認）"
               if is_dir_input else ""))
        return {
            "kind": "plain", "folder": str(folder), "source_path": source,
            "full": None, "full_names": [], "clips": {}, "events": [],
            "warnings": warnings, "json_status": json_status,
            "reason": " / ".join(warnings[:3]),
            "target_player": {}, "media": {
                "videos": [p.name for p in video_files]},
            "meta_video_start_ts_ns": meta_start_ns,
        }

    # Exact identity/gameId validation.  Reject metadata on mismatch.
    basic = clip_events.get("basicGameData") \
        if isinstance(clip_events, dict) else None
    if basic is not None and not isinstance(basic, dict):
        warnings.append("basicGameData の形式が不正")
        basic = {}
    basic = basic or {}
    roster = total.get("playerList") if isinstance(total, dict) else None
    _id_warnings, target_player, rejected = _validate_identity(
        basic, roster, match_detail)
    warnings.extend(_id_warnings)
    if rejected:
        warnings.append(rejected)
        warnings.append(
            "別試合素材を掴まないため、DORメタデータを使用せず"
            "従来経路 (recording offset 0) にフォールバックします")
        return {
            "kind": "plain", "folder": str(folder), "source_path": source,
            "full": None, "full_names": full_names, "clips": {},
            "events": [], "warnings": warnings,
            "json_status": json_status,
            "reason": rejected, "target_player": target_player,
            "media": {"videos": [p.name for p in video_files]},
            "meta_video_start_ts_ns": meta_start_ns,
        }
    if json_status.get("ClipEvents.json") == "missing":
        warnings.append(
            "ClipEvents.json が無いためクリップ情報は使用しません")
    if json_status.get("ReplayOffsets.json") == "missing":
        warnings.append(
            "ReplayOffsets.json が無いため recOffsetSec から計算します"
            "（約1秒ずれる場合があります）")

    # Events: TotalEvents truth first, then verified exports.
    events, total_by_id, _raw_rows = _parse_total_events_raw(total)
    events_source = "TotalEvents.json" if events else None
    total_game_id = target_player.get("game_id") \
        or target_player.get("match_id")
    valid_exports = []
    for doc in exports:
        doc_mid = doc.get("match_id")
        if doc_mid is not None and total_game_id is not None \
                and doc_mid != total_game_id:
            warnings.append(
                f"{doc['name']} の match_id が gameId と完全一致しないため"
                "無視しました")
            continue
        ver = doc.get("same_match_verification")
        if isinstance(ver, dict) and ver.get("roster_ok") is False:
            warnings.append(
                f"{doc['name']} は roster_ok=false のため無視しました")
            continue
        valid_exports.append(doc)
    if not events:
        for doc in valid_exports:
            if doc.get("events"):
                events = [dict(e) for e in doc["events"]]
                events_source = doc["name"]
                break
    if not events and json_status.get("TotalEvents.json") == "missing":
        warnings.append(
            "TotalEvents.json が無いためイベント一覧は空です")
    elif not events and json_status.get("TotalEvents.json") == "corrupt":
        warnings.append(
            "TotalEvents.json が壊れているためイベント一覧を使用できません")

    # Annotate target player's role on each kill.  TotalEvents.json uses
    # tag-less player names while basicGameData.summonerName is name#tag;
    # both were already proven to belong to the same verified match.
    target_name = target_player.get("summoner_name")
    if isinstance(target_name, str) and target_name:
        short_name = target_name.rsplit("#", 1)[0].strip() or target_name
        names = {target_name, short_name}

        def _is_target(name):
            return isinstance(name, str) and name in names

        involved = 0
        for ev in events:
            role = None
            if _is_target(ev.get("killer")):
                role = "killer"
            elif _is_target(ev.get("victim")):
                role = "victim"
            elif any(_is_target(a) for a in (ev.get("assists") or [])):
                role = "assist"
            ev["target_role"] = role
            ev["target_involved"] = role is not None
            if role:
                involved += 1
        target_player["involved_kills"] = involved

    full_path = _pick_full_recording(
        folder, clip_events, full_names, meta)

    clips = {}
    for key, val in clip_events.items() if isinstance(clip_events, dict) \
            else []:
        if not isinstance(key, str) or not isinstance(val, dict):
            continue
        if key == "basicGameData":
            continue
        cd = val.get("clipData")
        if not isinstance(cd, dict):
            continue
        etype = str(cd.get("eventType") or "").strip().lower()
        if etype in DOR_FULL_TYPES:
            continue
        if not _safe_entry_name(key):
            warnings.append(
                f"ClipEvents.json のファイル名が不正なため無視: {key[:80]}")
            continue
        rec_offset = _finite(cd.get("recOffsetSec"))
        ro = offsets.get(key) if isinstance(offsets, dict) else None
        ro = ro if isinstance(ro, dict) else {}
        ro_offset = _finite(ro.get("offsetSec"))
        ro_v0 = _finite(ro.get("v0Ns"))
        derived = None
        if ro_v0 is not None and meta_start_ns is not None:
            derived = (ro_v0 - meta_start_ns) / 1_000_000_000.0
        # ReplayOffsets offsetSec is a slightly earlier match time; the
        # frame-verified position inside the full recording is recOffsetSec
        # (which equals (v0Ns - meta.video_start_ts_ns)/1e9).
        if rec_offset is not None:
            start = rec_offset
            basis = "ClipEvents.recOffsetSec"
        elif derived is not None:
            start = derived
            basis = "ReplayOffsets.v0Ns - meta.video_start_ts_ns"
        elif ro_offset is not None:
            start = ro_offset
            basis = "ReplayOffsets.offsetSec"
        else:
            start = None
            basis = "missing"
        p = folder / key
        exists = False
        try:
            exists = p.is_file()
        except OSError:
            exists = False
        # eventData event ids cross-checked with TotalEvents (truth).
        event_ids = []
        raw_event_data = val.get("eventData")
        if not isinstance(raw_event_data, list):
            raw_event_data = []
            warnings.append(
                f"クリップ {key} の eventData が読めませんでした")
        dropped = 0
        for row in raw_event_data:
            if not isinstance(row, dict):
                dropped += 1
                continue
            eid = _coerce_event_id(row.get("EventID"))
            if eid is None:
                dropped += 1
                continue
            if total_by_id:
                total_row = total_by_id.get(eid)
                if total_row is None:
                    dropped += 1
                    continue
                rt = _finite(row.get("EventTime"))
                tt = _finite(total_row.get("EventTime"))
                if rt is not None and tt is not None \
                        and abs(rt - tt) > 2.0:
                    dropped += 1
                    continue
            if eid not in event_ids:
                event_ids.append(eid)
        if dropped:
            warnings.append(
                f"クリップ {key} のイベント {dropped} 件は全体イベントと"
                "一致しないため除外しました")
        clip_end = _finite(cd.get("clipEndTime"))
        if clip_end is not None and start is not None \
                and start > clip_end + 0.01:
            warnings.append(
                f"クリップ {key} の開始位置 {start:.3f}s が clipEndTime "
                f"{clip_end:.3f}s を超えています")
        clips[key.lower()] = {
            "name": key, "path": str(p), "exists": exists,
            "start_offset": (round(start, 6)
                             if start is not None else None),
            "offset_basis": basis,
            "offset_sec": ro_offset,
            "rec_offset_sec": rec_offset,
            "derived_offset_sec": (round(derived, 6)
                                   if derived is not None else None),
            "clip_end_time": clip_end,
            "event_type": cd.get("eventType"),
            "event_ids": sorted(set(event_ids)),
            "raw_duration": None,
        }
        if exists and probe_fn is not None:
            try:
                info = probe_fn(str(p)) or {}
                raw_dur = _finite(info.get("duration"))
                clips[key.lower()]["raw_duration"] = raw_dur
                if (raw_dur is not None and raw_dur > 0
                        and clip_end is not None and start is not None):
                    declared = clip_end - start
                    if declared > 0 and raw_dur > declared + 1.5:
                        # メインアプリ dor_clips.build_clips と同じ方式:
                        # 宣言区間より長いファイルは末尾が clipEndTime に
                        # 一致するプリイベントバッファ付きクリップ。
                        new_start = max(0.0, clip_end - raw_dur)
                        start = new_start
                        clips[key.lower()]["start_offset"] = round(
                            new_start, 6)
                        clips[key.lower()]["offset_basis"] = \
                            "clip_end_minus_duration"
                        clips[key.lower()]["duration_mismatch"] = True
                        warnings.append(
                            f"クリップ {key} は実長 {raw_dur:.2f}s が"
                            f"JSON区間 {declared:.2f}s より長いため、"
                            "末尾を clipEndTime に合わせて開始位置を"
                            f" {new_start:.3f}s に補正しました"
                            " (clip_end_minus_duration)")
                    elif declared > 0 and abs(raw_dur - declared) > 1.5:
                        clips[key.lower()]["duration_mismatch"] = True
                        warnings.append(
                            f"クリップ {key} の実長 {raw_dur:.2f}s が"
                            f"JSONの区間 {declared:.2f}s と合いません"
                            "（開始位置は recOffsetSec を優先）")
            except Exception:
                pass
    full = None
    if full_path is not None:
        full_dur = None
        if probe_fn is not None:
            try:
                info = probe_fn(str(full_path)) or {}
                full_dur = _finite(info.get("duration"))
            except Exception:
                pass
        full = {
            "path": str(full_path), "name": full_path.name,
            "start_offset": 0.0,
            "offset_basis": "full recording == match timeline (verified)",
            "raw_duration": full_dur,
        }
    if full is None and folder is not None:
        warnings.append(
            "フル録画ファイルがフォルダー内に見つかりません")

    media_videos = [p.name for p in video_files]
    clip_names = {info["name"] for info in clips.values()
                  if isinstance(info, dict) and info.get("name")}
    highlights = [n for n in media_videos if n not in clip_names
                  and full is not None and n != full.get("name")]
    exports_summary = [
        {"name": d.get("name"), "events": len(d.get("events") or []),
         "match_id": d.get("match_id"),
         "sync_offset_seconds": d.get("sync_offset_seconds")}
        for d in valid_exports]
    return {
        "kind": "dor",
        "folder": str(folder),
        "source_path": source,
        "full": full,
        "full_names": full_names,
        "clips": clips,
        "events": events,
        "events_source": events_source,
        "exports": exports_summary,
        "meta_video_start_ts_ns": meta_start_ns,
        "json_status": json_status,
        "warnings": warnings,
        "target_player": target_player,
        "media": {
            "videos": media_videos,
            "clip_count": len(clips),
            "full": full.get("name") if isinstance(full, dict) else None,
            "highlights": highlights,
        },
    }


def resolve_recording_input(source_path, probe_fn=None):
    """Resolve a recording path that may be a folder or an mp4 in a folder.

    Returns ``(video_path_or_None, context_or_None)``.  For a folder input the
    whole folder is read; the full recording is chosen from the DOR metadata
    or, when metadata is absent/corrupt, the largest video in the folder.
    """
    if not source_path:
        return None, None
    try:
        p = Path(str(source_path))
    except (OSError, ValueError, TypeError):
        return None, None
    if p.is_dir():
        # fix94: selecting the parent (e.g. E:\\lol\\DOR) works too:
        # if this folder itself has no video/JSON, descend into the
        # newest subfolder that looks like a DOR match folder.
        try:
            has_own = bool(_video_files(p)) or any(p.glob("*.json"))
        except Exception:
            has_own = True
        if not has_own:
            subs = []
            try:
                for sub in p.iterdir():
                    if sub.is_dir() and (any(sub.glob("*.json"))
                                         or _video_files(sub)):
                        subs.append(sub)
            except Exception:
                subs = []
            if subs:
                subs.sort(key=lambda x: x.stat().st_mtime,
                          reverse=True)
                return resolve_recording_input(
                    str(subs[0]), probe_fn=probe_fn)
        ctx = load_dor_context(p, probe_fn=probe_fn)
        full = (ctx.get("full") or {}) if isinstance(ctx, dict) else {}
        if full.get("path"):
            try:
                if Path(str(full["path"])).is_file():
                    return str(full["path"]), ctx
            except (OSError, ValueError):
                pass
        best, best_size = None, -1
        # fix105: mp4 may sit in a subfolder of the chosen folder.
        _vids = _video_files(p)
        if not _vids:
            try:
                for sub in sorted(p.iterdir()):
                    if sub.is_dir():
                        _vids.extend(_video_files(sub))
            except OSError:
                pass
        for v in _vids:
            try:
                size = v.stat().st_size
            except OSError:
                continue
            if size > best_size:
                best, best_size = v, size
        if best is not None:
            return str(best), ctx
        return None, ctx
    if p.is_file():
        ctx = load_dor_context(p, probe_fn=probe_fn)
        return str(p), ctx
    return None, None


def candidate_sources(context, source_path, anchor_time=None, event_id=None):
    """Ordered source candidates for a shot anchored at ``anchor_time``.

    * A clip assigned to the kill's EventID is preferred (folder-wide load).
    * Then the original mapped source (known clip or full recording).
    * Then the folder's full recording.
    * Then other clips whose recorded offset is closest to the kill.
    """
    if not isinstance(context, dict) or context.get("kind") != "dor":
        if not source_path:
            return []
        return [{
            "path": str(source_path), "offset": 0.0,
            "kind": "recording",
            "offset_basis": "none (source time == match time)",
            "allow_start_pad": True,
            "name": Path(str(source_path)).name,
        }]
    src_norm = _norm_path(source_path) if source_path else ""
    out, seen = [], set()

    def add(cand):
        if not cand or not cand.get("path"):
            return
        key = _norm_path(cand["path"])
        if key in seen:
            return
        seen.add(key)
        out.append(cand)

    full = context.get("full")
    full_cand = None
    if isinstance(full, dict) and full.get("path"):
        try:
            if Path(full["path"]).is_file():
                full_cand = {
                    "path": full["path"], "offset": 0.0,
                    "kind": "full_recording",
                    "offset_basis": full.get("offset_basis", "full"),
                    "allow_start_pad": True,
                    "name": full.get("name") or Path(full["path"]).name,
                    "duration_hint": full.get("raw_duration"),
                }
        except OSError:
            full_cand = None
    clips = context.get("clips")
    clip_cands_all = []
    if isinstance(clips, dict):
        for low, info in clips.items():
            if not isinstance(info, dict) or not info.get("exists"):
                continue
            if info.get("start_offset") is None:
                continue
            clip_cands_all.append({
                "path": info["path"],
                "offset": float(info["start_offset"]),
                "kind": "dor_clip",
                "offset_basis": info.get("offset_basis", "clip"),
                # Clips start at the recorded offset; do not fabricate
                # pre-kill time by freezing before the clip's first frame.
                "allow_start_pad": False,
                "name": info.get("name") or Path(info["path"]).name,
                "duration_hint": info.get("raw_duration"),
                "_event_ids": info.get("event_ids") or [],
                "_event_type": str(info.get("event_type") or ""),
            })
    # 1) Clip assigned to this kill's EventID (main event preferred over Object).
    if event_id is not None:
        try:
            eid_int = int(event_id)
        except (TypeError, ValueError):
            eid_int = None
        if eid_int is not None:
            assigned = [c for c in clip_cands_all
                        if eid_int in (c.get("_event_ids") or [])]
            assigned.sort(key=lambda c: (
                1 if c.get("_event_type") == "Object" else 0,
                c["path"].lower()))
            for c in assigned:
                add({k: v for k, v in c.items()
                     if not k.startswith("_")})
    # 2) Original source: full recording?
    if full_cand and _norm_path(full_cand["path"]) == src_norm:
        add(full_cand)
    # 3) Original source: a known DOR clip?
    if isinstance(clips, dict):
        for low, info in clips.items():
            if not isinstance(info, dict) or not info.get("exists"):
                continue
            if _norm_path(info.get("path")) != src_norm:
                continue
            if info.get("start_offset") is None:
                continue
            add({
                "path": info["path"],
                "offset": float(info["start_offset"]),
                "kind": "dor_clip",
                "offset_basis": info.get("offset_basis", "clip"),
                "allow_start_pad": False,
                "name": info.get("name") or Path(info["path"]).name,
                "duration_hint": info.get("raw_duration"),
            })
    # 4) Folder full recording automatically (e.g. folder input/highlight).
    if full_cand:
        add(full_cand)
    # 5) Other DOR clips, nearest offset first.
    anchor = _finite(anchor_time, 0.0)
    clip_cands = []
    for c in clip_cands_all:
        key = _norm_path(c["path"])
        if key in seen:
            continue
        item = {k: v for k, v in c.items() if not k.startswith("_")}
        item["_dist"] = abs(float(item["offset"]) - anchor)
        clip_cands.append(item)
    clip_cands.sort(key=lambda c: (c["_dist"], c["path"].lower()))
    for c in clip_cands:
        c.pop("_dist", None)
        add(c)
    return out


def map_time_to_source_position(kill_time, source_offset=0.0):
    """Map a match-time kill to a source-local position (subtract offset)."""
    t = _finite(kill_time)
    if t is None:
        raise KillMappingError(f"キル時刻が数値ではありません: {kill_time!r}")
    off = _finite(source_offset, 0.0)
    if off is None:
        off = 0.0
    pos = t - off
    if pos < -1e-6:
        raise KillMappingError(
            f"キル時刻 {t:.3f}s は素材オフセット {off:.3f}s より前です")
    return round(max(0.0, pos), 3)


def map_window_to_source(start, end, anchor_time, source_offset,
                         source_duration, allow_start_pad=False,
                         start_pad_limit=5.0, tolerance=0.05):
    """Validate and map a shot window to source-local coordinates.

    Raises ``KillMappingError`` instead of clamping out-of-range windows.
    """
    dur = _finite(source_duration)
    if dur is None or dur <= 0:
        raise KillMappingError("素材の尺を取得できません")
    off = _finite(source_offset, 0.0)
    if off is None:
        off = 0.0
    s = _finite(start)
    e = _finite(end)
    a = _finite(anchor_time, s)
    if s is None or e is None or a is None:
        raise KillMappingError("ショット時刻が不正です")
    ls, le, la = s - off, e - off, a - off
    if le <= ls:
        raise KillMappingError(
            f"ショット区間が不正です ({ls:.3f}..{le:.3f}s)")
    if la < -tolerance or la > dur + tolerance:
        raise KillMappingError(
            f"キル位置 {la:.3f}s が素材範囲外 (0..{dur:.3f}s)")
    if le > dur + tolerance:
        raise KillMappingError(
            f"ショット終端 {le:.3f}s が素材終端 {dur:.3f}s を超えます")
    pad_limit = max(0.0, _finite(start_pad_limit, 5.0) or 5.0)
    if ls < -tolerance:
        if allow_start_pad and ls >= -(pad_limit + tolerance):
            pass  # existing freeze-pad path handles pre-roll
        else:
            raise KillMappingError(
                f"キル前の切り出し開始 {ls:.3f}s が素材先頭より前です"
                f"（素材尺 {dur:.3f}s）")
    return {
        "source_start": round(ls, 3),
        "source_end": round(le, 3),
        "source_anchor": round(la, 3),
    }


def detect_duplicate_intervals(shots, overlap_ratio=0.5,
                               across_sources=False):
    """Return pairs of shots that reuse the same (overlapping) interval.

    With ``across_sources=True`` the match-time window is compared
    regardless of which file (full recording vs DOR clip) represents it:
    the same kill rendered from a clip and from the full recording is
    still the same scene and must not be repeated.
    """
    if not isinstance(shots, (list, tuple)):
        return []
    items = []
    for idx, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        off = _finite(shot.get("source_offset"), 0.0)
        if off is None:
            off = 0.0
        s = _finite(shot.get("start"))
        e = _finite(shot.get("end"))
        if s is None or e is None or e <= s:
            continue
        src = (shot.get("render_source") or shot.get("source_video")
               or shot.get("source") or "<default>")
        if isinstance(src, os.PathLike):
            src = str(src)
        if across_sources:
            key = "<match-timeline>"
            start, end = s, e
        else:
            key = (_norm_path(src) if src and src != "<default>"
                   else "<default>")
            start, end = s - off, e - off
        items.append({
            "idx": idx,
            "id": str(shot.get("shot_id", f"#{idx + 1}")),
            "source": str(src), "key": key,
            "start": start, "end": end,
        })
    issues = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if a["key"] != b["key"]:
                continue
            overlap = min(a["end"], b["end"]) - max(a["start"], b["start"])
            if overlap <= 0.0:
                continue
            min_dur = min(a["end"] - a["start"], b["end"] - b["start"])
            ratio = overlap / min_dur if min_dur > 0 else 0.0
            same_bounds = (abs(a["start"] - b["start"]) < 0.35
                           and abs(a["end"] - b["end"]) < 0.35)
            if same_bounds or ratio >= overlap_ratio:
                issues.append({
                    "a": a["id"], "b": b["id"], "source": a["source"],
                    "overlap": round(overlap, 3),
                    "ratio": round(ratio, 3),
                    "interval_a": [round(a["start"], 3),
                                   round(a["end"], 3)],
                    "interval_b": [round(b["start"], 3),
                                   round(b["end"], 3)],
                })
    return issues
