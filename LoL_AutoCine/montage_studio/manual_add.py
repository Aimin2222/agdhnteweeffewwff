"""Step-3 core for manual kill-time add: video time -> match time -> validated entry.

Pure logic, no GUI and no tkinter. The Studio GUI (desktop.py) gathers field
values and calls build_manual_add; this module does the conversion and the
validation so it can be tested headlessly on any OS.

Uses step-2 montage_studio/manual_events.py (validate_manual_events) and
montage_studio/planner.py (Sync). The GUI input is VIDEO time (seconds); it is
converted to MATCH time with Sync.to_match() and then validated against the
sync anchors [match0, match1]. validate_manual_events rejects out-of-range
times with a clear reason, because planner.impacts would otherwise silently
drop them. On any failure nothing is added and ValueError carries the reason.

Design decisions (step 3):
* The killer entry is the "champion name" the design doc lists as optional:
  the killer IS the champion/player name, so no separate champion field.
* No notes field in step 3. Notes have nowhere to be shown until step 4's
  event-list display, and validate_manual_events strips unknown keys, so
  keeping notes would need a side store for a field with no visible use yet.
  Notes are deferred to step 4.
* The victim entry is pre-filled with "敵" in the GUI (the common case is a
  kill by the target player on an enemy); the user overwrites it when known.
"""

from __future__ import annotations

import math
import os

from .manual_events import SCHEMA, validate_manual_events
from .planner import PlanError, Sync


def _next_manual_id(existing_entries):
    """Next stable manual-event id ("m1", "m2", ...) after the existing ones."""
    n = 0
    for entry in existing_entries or []:
        if not isinstance(entry, dict):
            continue
        ident = entry.get("id")
        if isinstance(ident, str) and ident.startswith("m") \
                and ident[1:].isdigit():
            n = max(n, int(ident[1:]))
    return f"m{n + 1}"


def build_manual_add(existing_entries, video_time, anchors, killer, victim):
    """Validate one manual kill add and return the new entry list.

    existing_entries: validated manual entries (as returned by
        validate_manual_events); never mutated.
    video_time: the entered VIDEO time in seconds (float).
    anchors: dict with match0/video0/match1/video1 (floats) -- the manual
        sync anchors from the GUI.
    killer, victim: non-empty strings (the GUI resolves the killer default
        from the player aliases before calling).

    Returns (entries, match_time, warnings): the new time-ordered entry list,
    the converted match time, and any non-blocking warnings.
    Raises ValueError with a clear reason; nothing is added on failure.
    """
    if not isinstance(video_time, (int, float)) \
            or isinstance(video_time, bool) \
            or not math.isfinite(video_time):
        raise ValueError("録画時刻は有限の数値で入力してください")
    video_time = float(video_time)
    if video_time < 0:
        raise ValueError("録画時刻は0以上の数値で入力してください")
    if not isinstance(anchors, dict):
        raise ValueError("同期アンカーが不正です")
    try:
        sync = Sync(float(anchors["match0"]), float(anchors["video0"]),
                    float(anchors["match1"]), float(anchors["video1"]))
    except (KeyError, TypeError, ValueError) as exc:
        # Sync raises PlanError (a ValueError) on bad anchors; float() raises
        # TypeError/ValueError on non-numeric fields.
        raise ValueError(f"同期アンカーが不正です：{exc}")
    match_time = sync.to_match(video_time)
    killer = killer.strip() if isinstance(killer, str) else ""
    victim = victim.strip() if isinstance(victim, str) else ""
    if not killer:
        raise ValueError("キラーを入力してください（空の場合は対象名を使います）")
    if not victim:
        raise ValueError("ビクティムを入力してください")
    candidate = {"id": _next_manual_id(existing_entries), "action": "add",
                 "time": match_time, "killer": killer, "victim": victim,
                 "assisters": []}
    payload = {"schema": SCHEMA,
               "events": list(existing_entries or []) + [candidate]}
    result = validate_manual_events(payload, sync.match0, sync.match1)
    if result.problems:
        raise ValueError("追加できません：\n" + "\n".join(result.problems))
    return result.entries, match_time, list(result.warnings)


def manual_events_path_for(events_json, recording, replay=None):
    """File path for the manual-events JSON, beside events_json (or recording).

    events_json, recording: path strings (may be empty). replay: the ROFL
    path (optional, replay-only scan mode). Returns the path string, or
    None when none is given (then the list stays in memory only).

    Priority: events_json > recording > replay. The replay fallback
    matters in replay-only scan mode: before the scan runs there is no
    events_json and no recording, so without it a manual kill added
    pre-scan would have nowhere to save (and Studio.start() would
    refuse to start). The file sits beside the ROFL as
    <replay-stem>_manual.json.
    """
    events_json = events_json.strip() if isinstance(events_json, str) else ""
    if events_json:
        return os.path.splitext(events_json)[0] + "_manual.json"
    recording = recording.strip() if isinstance(recording, str) else ""
    if recording:
        folder = os.path.dirname(recording)
        name = "manual_events.json"
        return os.path.join(folder, name) if folder else name
    replay = replay.strip() if isinstance(replay, str) else ""
    if replay:
        return os.path.splitext(replay)[0] + "_manual.json"
    return None
