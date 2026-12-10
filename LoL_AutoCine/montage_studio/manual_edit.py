"""Step-4 core for manual kill-time edit/delete: event list, notes, persistence.

Pure logic, no GUI and no tkinter. The Studio GUI (desktop.py) gathers field
values and calls these functions; this module does the file load/save, the
edit/delete operations and the list-row building, so it can be tested
headlessly on any OS.

Uses step-2 montage_studio/manual_events.py (SCHEMA, validate_manual_events)
and step-3 montage_studio/manual_add.py (_next_manual_id), plus
montage_studio/planner.py (Sync) for the video-time display.

Saved-file model (step 4 decision):
* The manual-events JSON file is a CURRENT-STATE list, not a journal. It
  holds the entries that are in force right now (``"add"`` / ``"edit"``
  only). A delete removes the entry from the list and the file is saved
  without it; no tombstone ``"delete"`` entry is ever written by the GUI.
* A ``"delete"`` entry found in a file (hand-written, or written by another
  tool) is applied on load -- it cancels the ``"add"`` with the same id in
  the same file, exactly as step-2 validate/merge define it -- and is then
  dropped from the returned list. A delete naming an unknown id is a load
  error with a clear reason, like step-2 validation.
* An edit of a saved manual ADD replaces that add entry in place (same
  stable ``id``, stays ``action: "add"``, ``"source": "manual"``). There is
  no scanner original to preserve for a user-made add.
* An edit of a SCANNER event is an ``"edit"`` entry: ``event_id`` (the
  scanner event), new ``time``, ``"source": "manual_edit"``. ``original_time``
  is left absent here -- the GUI does not load scanner events, so it cannot
  know the original time; step-2 merge fills it from the scanner event
  (step 5). Re-editing the same scanner event reuses the existing edit
  entry's stable ``id``. Deleting the edit entry reverts the scanner event
  to its original time at merge.

Notes decision (step 4):
* Notes live in a SEPARATE top-level ``"notes"`` field of the same JSON
  file, keyed by the stable manual-event ``id`` (``{"m1": "memo", ...}``).
  They are NOT put inside the event entries, because step-2
  ``validate_manual_events`` drops unknown fields -- a note stored in an
  entry would be lost on the next load/validate round-trip.
* The ``events`` list therefore keeps exactly the step-2 validated shape,
  so validation and the step-5 merge keep working unchanged, and
  ``validate_manual_events`` ignores the extra top-level ``"notes"`` key
  (old files without ``notes`` still load fine).
* A note survives an edit (the id is unchanged) and is dropped when its
  event is deleted. Notes are stripped; empty notes are dropped; a note
  longer than NOTE_MAX_CHARS is rejected on edit input with a clear reason.
  On load, over-long notes are kept as-is (the file is the user's own data;
  the limit only applies to new input through the GUI).

Loading (load_manual_file):
* Structural validation only -- NO sync-anchor range check. The GUI can load
  a previous session's file as soon as the path is known, before the user
  re-enters the sync anchors. The anchor range is checked on every mutation
  (add/edit re-validate the whole list) and at plan time (step 5).
* Consequence: if the user re-anchors with a different range between
  sessions, a saved entry can become out of range. The GUI flags such rows
  in the list; the entry can still be deleted (delete needs no validation),
  and editing it re-validates the whole list, so a stale sibling entry must
  be deleted or fixed first. The failure reason names the offending entry.
"""

from __future__ import annotations

import json
import math

from .manual_add import _next_manual_id
from .manual_events import SCHEMA, validate_manual_events
from .planner import PlanError, Sync

NOTE_MAX_CHARS = 500
# Wide-open dummy anchors for the structural pass: any realistic match time
# (a match is far under 1e9 seconds) passes, so this only checks shape,
# names, duplicate ids/times and delete targets -- never the anchor range.
_STRUCTURAL_MATCH0 = -1e9
_STRUCTURAL_MATCH1 = 1e9

KIND_ADD = "手動追加"
KIND_EDIT = "修正"


def _is_number(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def _check_note(note):
    """Validate a note string for new input; return the stripped note."""
    if note is None:
        return ""
    if not isinstance(note, str):
        raise ValueError("備考は文字列で入力してください")
    note = note.strip()
    if len(note) > NOTE_MAX_CHARS:
        raise ValueError(
            f"備考は{NOTE_MAX_CHARS}文字以内で入力してください"
            f"（入力：{len(note)}文字）")
    return note


def _clean_notes(raw):
    """Extract the notes dict from a loaded payload.

    raw: the top-level ``"notes"`` value (or None). Returns {id: text} with
    non-string keys/values dropped and empty notes dropped.
    """
    notes = {}
    if not isinstance(raw, dict):
        return notes
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text:
            notes[key.strip()] = text
    return notes


def _validate_with_anchors(entries, match0, match1):
    """Re-validate a full entry list against the sync anchors.

    Returns (validated_entries, warnings). Raises ValueError with the clear
    reasons when validation fails; nothing is changed on failure.
    """
    payload = {"schema": SCHEMA, "events": list(entries or [])}
    result = validate_manual_events(payload, match0, match1)
    if result.problems:
        raise ValueError("検証に失敗しました：\n" + "\n".join(result.problems))
    return result.entries, list(result.warnings)


def _sync_from_anchors(anchors):
    """Build a Sync from the GUI anchor dict; ValueError with a clear reason."""
    if not isinstance(anchors, dict):
        raise ValueError("同期アンカーが不正です")
    try:
        return Sync(float(anchors["match0"]), float(anchors["video0"]),
                    float(anchors["match1"]), float(anchors["video1"]))
    except (KeyError, TypeError, ValueError) as exc:
        # Sync raises PlanError (a ValueError) on bad anchors; float() raises
        # TypeError/ValueError on non-numeric fields.
        raise ValueError(f"同期アンカーが不正です：{exc}")


def load_manual_file(path):
    """Read a saved manual-events JSON file.

    path: file path string. Returns (entries, notes): entries in validated
    shape (``"add"`` / ``"edit"`` only, time-ordered; any ``"delete"``
    entries in the file are applied -- cancelling their target add -- and
    dropped), notes as {id: text} pruned to ids present in the entries.

    Raises FileNotFoundError when the file does not exist, and ValueError
    with a clear reason on bad JSON, wrong schema, a non-list ``events``,
    or a structurally invalid entry (bad id/action/time/names, duplicate
    ids/times, a delete naming an unknown id). The anchor range is NOT
    checked here (see the module docstring).
    """
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict):
        raise ValueError("手動イベントファイルはオブジェクト形式である必要があります")
    if payload.get("schema") != SCHEMA:
        raise ValueError(f"手動イベントファイルのスキーマは {SCHEMA!r} である必要があります")
    raw = payload.get("events")
    if not isinstance(raw, list):
        raise ValueError("手動イベントファイルには 'events' のリストが必要です")
    # Structural pass: shape, names, duplicate ids/times, delete targets.
    # The dummy anchors accept any realistic time, so the range is not
    # checked here.
    result = validate_manual_events(
        payload, _STRUCTURAL_MATCH0, _STRUCTURAL_MATCH1)
    if result.problems:
        raise ValueError(
            "手動イベントファイルが不正です：\n" + "\n".join(result.problems))
    # Apply deletes (cancel their target add) and drop them from the list.
    entries = []
    delete_ids = set()
    for entry in result.entries:
        if entry.get("action") == "delete":
            delete_ids.add(entry["id"])
        else:
            entries.append(entry)
    entries = [e for e in entries
               if not (e.get("action") == "add" and e.get("id") in delete_ids)]
    entries.sort(key=lambda e: e["time"])
    notes = _clean_notes(payload.get("notes"))
    keep_ids = {e["id"] for e in entries}
    notes = {k: v for k, v in notes.items() if k in keep_ids}
    return entries, notes


def save_manual_file(path, entries, notes=None):
    """Write the manual-events JSON file (current-state list + notes).

    entries: validated-shape entries (``"add"`` / ``"edit"``). notes: {id:
    text}; the ``"notes"`` key is omitted when empty. Raises OSError on
    write failure. Does not validate the entries (the GUI only ever saves
    validated lists); callers validate on mutation.
    """
    payload = {"schema": SCHEMA, "events": list(entries or [])}
    clean = _clean_notes(notes)
    keep_ids = {e.get("id") for e in payload["events"]
                if isinstance(e, dict)}
    clean = {k: v for k, v in clean.items() if k in keep_ids}
    if clean:
        payload["notes"] = clean
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def build_manual_edit(existing_entries, entry_id, video_time, anchors,
                      killer=None, victim=None, note=None):
    """Edit one saved manual event, selected from the list.

    existing_entries: validated manual entries; never mutated.
    entry_id: stable string id of the entry to edit.
    video_time: the new VIDEO time in seconds (float); converted to match
        time with Sync.to_match().
    anchors: dict with match0/video0/match1/video1 (floats).
    killer, victim: new names for an ``"add"`` entry (required, non-empty);
        ignored for an ``"edit"`` entry (a scanner correction only changes
        the time -- the names come from the scanner event).
    note: new note text ("" clears the note); None keeps the current note.
        The caller applies the returned notes dict.

    Returns (entries, notes_update, match_time, warnings): the new
    time-ordered entry list, the notes dict change as (id, text-or-"")
    or None when the note is unchanged, the converted match time, and any
    non-blocking warnings. Raises ValueError with a clear reason; nothing
    is changed on failure. The whole list is re-validated, so an invalid
    new time (out of range, duplicate) or an invalid sibling entry is
    rejected with its reason.
    """
    sync = _sync_from_anchors(anchors)
    if not _is_number(video_time):
        raise ValueError("録画時刻は有限の数値で入力してください")
    video_time = float(video_time)
    if video_time < 0:
        raise ValueError("録画時刻は0以上の数値で入力してください")
    match_time = sync.to_match(video_time)
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError("修正するイベントのIDが不正です")
    entry_id = entry_id.strip()
    target = None
    for entry in existing_entries or []:
        if isinstance(entry, dict) and entry.get("id") == entry_id:
            target = entry
            break
    if target is None:
        raise ValueError(f"手動イベント {entry_id!r} が見つかりません")
    new_note = None
    if note is not None:
        new_note = _check_note(note)
    changed = dict(target)
    if target.get("action") == "add":
        killer = killer.strip() if isinstance(killer, str) else ""
        victim = victim.strip() if isinstance(victim, str) else ""
        if not killer:
            raise ValueError("キラーを入力してください")
        if not victim:
            raise ValueError("ビクティムを入力してください")
        changed["killer"] = killer
        changed["victim"] = victim
    elif target.get("action") == "edit":
        # A scanner correction only changes the time; names stay with the
        # scanner event. original_time is kept as stored (merge fills it
        # when absent and checks staleness at step 5).
        pass
    else:
        raise ValueError(
            f"手動イベント {entry_id!r} は修正できません"
            f"（action={target.get('action')!r}）")
    changed["time"] = match_time
    replaced = [changed if isinstance(e, dict) and e.get("id") == entry_id
                else e for e in (existing_entries or [])]
    entries, warnings = _validate_with_anchors(
        replaced, sync.match0, sync.match1)
    notes_update = (entry_id, new_note) if new_note is not None else None
    return entries, notes_update, match_time, warnings


def build_scanner_edit(existing_entries, event_id, video_time, anchors,
                       note=None):
    """Create or replace an 'edit' entry correcting a scanner event's time.

    existing_entries: validated manual entries; never mutated.
    event_id: the scanner event_id (non-negative int) to correct.
    video_time: the new VIDEO time in seconds (float); converted to match
        time with Sync.to_match().
    anchors: dict with match0/video0/match1/video1 (floats).
    note: note text for the correction ("" clears); None keeps the current
        note when replacing an existing edit entry.

    Returns (entries, notes_update, match_time, warnings): the new
    time-ordered entry list (an existing edit for the same event_id is
    replaced in place, keeping its stable id; otherwise a new id is
    allocated), the notes dict change as (id, text-or-"") or None, the
    converted match time, and any non-blocking warnings. Raises ValueError
    with a clear reason; nothing is changed on failure. original_time is
    left absent -- step-2 merge fills it from the scanner event (step 5).
    """
    sync = _sync_from_anchors(anchors)
    if not _is_number(video_time):
        raise ValueError("録画時刻は有限の数値で入力してください")
    video_time = float(video_time)
    if video_time < 0:
        raise ValueError("録画時刻は0以上の数値で入力してください")
    if type(event_id) is not int or event_id < 0:
        raise ValueError("スキャナのイベントIDは0以上の整数で入力してください")
    match_time = sync.to_match(video_time)
    new_note = None
    if note is not None:
        new_note = _check_note(note)
    reuse_id = None
    for entry in existing_entries or []:
        if isinstance(entry, dict) and entry.get("action") == "edit" \
                and entry.get("event_id") == event_id:
            reuse_id = entry.get("id")
            break
    ident = reuse_id or _next_manual_id(existing_entries)
    candidate = {"id": ident, "action": "edit", "event_id": event_id,
                 "time": match_time, "original_time": None,
                 "source": "manual_edit"}
    if reuse_id is None:
        merged = list(existing_entries or []) + [candidate]
    else:
        merged = [candidate if isinstance(e, dict) and e.get("id") == reuse_id
                  else e for e in (existing_entries or [])]
    entries, warnings = _validate_with_anchors(
        merged, sync.match0, sync.match1)
    notes_update = (ident, new_note) if new_note is not None else None
    return entries, notes_update, match_time, warnings


def apply_manual_delete(existing_entries, entry_id):
    """Remove one manual event (an 'add' or an 'edit') from the list.

    existing_entries: validated manual entries; never mutated.
    entry_id: stable string id of the entry to delete.

    Returns the new time-ordered entry list. Raises ValueError with a clear
    reason when the id is unknown. Deleting an 'edit' entry reverts that
    scanner event to its original time at merge (step 5). No validation of
    the remaining entries is needed, so a stale (out-of-range) sibling entry
    never blocks a delete.
    """
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError("削除するイベントのIDが不正です")
    entry_id = entry_id.strip()
    kept = [e for e in (existing_entries or [])
            if not (isinstance(e, dict) and e.get("id") == entry_id)]
    if len(kept) == len(existing_entries or []):
        raise ValueError(f"手動イベント {entry_id!r} が見つかりません")
    kept.sort(key=lambda e: e["time"])
    return kept


def list_rows(entries, notes=None, anchors=None):
    """Build display rows for the GUI event list.

    entries: validated manual entries (time-ordered). notes: {id: text}.
    anchors: dict with match0/video0/match1/video1, or None. When the
    anchors are valid, each row gets its VIDEO time via Sync.to_video();
    otherwise video_time is None and the GUI shows "—".

    Returns a list of row dicts, time-ordered by match time:
    {"id", "action", "video_time" (float or None), "match_time" (float),
     "killer" (str or None), "victim" (str or None), "event_id" (scanner id
     for edits, else None), "kind" ("手動追加"/"修正"), "source"
     ("manual"/"manual_edit"), "note" (str), "out_of_range" (bool)}.
    For "edit" rows killer/victim are None -- the names live on the scanner
    event, which this GUI does not load -- and the row's kind carries the
    target event_id. "out_of_range" is True when the anchors are valid and
    the match time falls outside [match0, match1] (a stale entry after
    re-anchoring); the GUI flags such rows.
    """
    sync = None
    if anchors is not None:
        try:
            sync = _sync_from_anchors(anchors)
        except ValueError:
            sync = None
    notes = notes or {}
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        match_time = entry.get("time")
        video_time = None
        if sync is not None and _is_number(match_time):
            try:
                video_time = sync.to_video(float(match_time))
            except PlanError:
                video_time = None
        out_of_range = False
        if sync is not None and _is_number(match_time):
            out_of_range = not (sync.match0 <= float(match_time)
                                <= sync.match1)
        action = entry.get("action")
        event_id = entry.get("event_id") if action == "edit" else None
        rows.append({
            "id": entry.get("id"),
            "action": action,
            "video_time": video_time,
            "match_time": float(match_time) if _is_number(match_time) else None,
            "killer": entry.get("killer") if action == "add" else None,
            "victim": entry.get("victim") if action == "add" else None,
            "event_id": event_id,
            "kind": KIND_EDIT if action == "edit" else KIND_ADD,
            "source": entry.get("source"),
            "note": notes.get(entry.get("id"), "") if isinstance(notes, dict) else "",
            "out_of_range": out_of_range,
        })
    rows.sort(key=lambda r: (r["match_time"] is None, r["match_time"]))
    return rows
