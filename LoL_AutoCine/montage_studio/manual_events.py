"""Manual kill-time events: validation and merge (kill-time edit, step 2).

Pure stdlib. No GUI, no media access, no writes to events_json.
Implements DESIGN_KILL_TIME_EDIT.md section 6 step 2 and the step-1
decisions (killtime-step1-design-muse.md).

A manual-events file is a JSON document::

    {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1", "events": [...]}

Each entry has a stable string ``id`` and an ``action``:

* ``"add"``    -- a new kill: ``time`` (match seconds), ``killer``,
  ``victim``, ``assisters`` (optional, default ``[]``).
* ``"edit"``   -- correct a scanner event's time: ``event_id`` (the scanner
  event to correct), ``time`` (new match time), ``original_time`` (optional;
  the merge fills it from the scanner event when absent).
* ``"delete"`` -- remove the manual event with the same ``id`` (cancels an
  ``"add"`` with that id in the same payload).

Validation decisions (step 2):
* ``time`` must be a finite number inside the verified sync anchors
  ``[match0, match1]`` (inclusive). Out-of-range entries are rejected with a
  clear reason (planner.impacts would otherwise silently drop them).
* Duplicate times are REJECTED with a clear reason, not merely warned:
  two events at the same moment would be ambiguous for the plan, so the
  later entry is rejected and the caller is told why.
* Entries are returned time-ordered (add/edit by ``time``; delete entries,
  which carry no time, are appended at the end).
* The caller must not merge when ``Validation.problems`` is non-empty;
  ``entries`` then holds only the entries that passed, for inspection.

Merge (step 5 integration point: prepare() right after scan_rows, right
before impacts): scanner events are never mutated and events_json is never
touched. Manual adds get ``"source": "manual"`` and an ``event_id`` from
1_000_000+ (collision-checked against scanner ids). Edits replace the target
scanner event's time and get ``"source": "manual_edit"`` plus
``"original_time"``. Deletes remove the manual event with the matching id.
The merged list is time-ordered and contains only normalized event dicts
(``event_id``/``time``/``killer``/``victim``/``assisters`` plus ``source``),
so planner.impacts() can consume it unchanged.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

SCHEMA = "AC_MONTAGE_MANUAL_EVENTS_V1"
MANUAL_ID_BASE = 1_000_000
# planner.impacts silently drops a repeat (killer, victim) pair within 1.5s.
PAIR_WINDOW = 1.5
ACTIONS = ("add", "edit", "delete")


class ManualEventError(ValueError):
    """A rejected manual event (clear reason, never a silent drop)."""


@dataclass
class Validation:
    """Result of validate_manual_events."""
    entries: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.problems


def _is_number(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def _ident(value, label, where, problems):
    """Validate a non-empty string identifier (max 128 chars, like planner)."""
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        problems.append(
            f"{where}: {label} must be a non-empty string (max 128 chars)")
        return None
    return value.strip()


def _norm_name(value):
    return "".join(value.split()).casefold() if isinstance(value, str) else ""


def _check_time(value, where, match0, match1, problems):
    """Validate a match-time value; return the float or None."""
    if not _is_number(value):
        problems.append(f"{where}: time must be a finite number")
        return None
    t = float(value)
    if not match0 <= t <= match1:
        problems.append(
            f"{where}: time {t} is outside the verified sync anchors "
            f"[{match0}, {match1}]")
        return None
    return t


def validate_manual_events(payload, match0, match1):
    """Validate a manual-events JSON payload.

    payload: a dict ``{"schema": ..., "events": [...]}``, a bare list of
    entries, or a JSON string of either form.
    match0, match1: the verified sync anchors (match seconds, inclusive).

    Returns a Validation(entries, problems, warnings). ``entries`` holds the
    entries that passed (add/edit time-ordered, deletes appended at the end);
    ``problems`` holds a clear reason per rejected entry; ``warnings`` holds
    non-blocking notes. Do not merge when ``problems`` is non-empty.
    """
    problems = []
    warnings = []
    if not _is_number(match0) or not _is_number(match1):
        problems.append("sync anchors match0/match1 must be finite numbers")
        return Validation([], problems, warnings)
    match0 = float(match0)
    match1 = float(match1)
    if match0 > match1:
        problems.append(
            f"sync anchors are reversed: match0 {match0} > match1 {match1}")
        return Validation([], problems, warnings)

    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeDecodeError) as exc:
            problems.append(f"manual events payload is not valid JSON: {exc}")
            return Validation([], problems, warnings)
    if isinstance(payload, dict):
        if payload.get("schema") != SCHEMA:
            problems.append(f"manual events schema must be {SCHEMA!r}")
            return Validation([], problems, warnings)
        raw = payload.get("events")
        if not isinstance(raw, list):
            problems.append("manual events payload needs an 'events' list")
            return Validation([], problems, warnings)
    elif isinstance(payload, list):
        raw = payload
    else:
        problems.append("manual events payload must be an object or a list")
        return Validation([], problems, warnings)

    add_ids = set()
    for entry in raw:
        if isinstance(entry, dict) and entry.get("action") == "add":
            ident = entry.get("id")
            if isinstance(ident, str) and ident.strip():
                add_ids.add(ident.strip())

    timed = []   # validated add/edit entries
    deletes = []  # validated delete entries
    seen_ids = set()
    seen_times = {}  # time -> entry id, for the duplicate-time rejection
    for index, entry in enumerate(raw):
        where = f"entry {index}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: manual event must be an object")
            continue
        ident = _ident(entry.get("id"), "id", where, problems)
        if ident is None:
            continue
        where = f"manual event {ident!r}"
        action = entry.get("action")
        if action not in ACTIONS:
            problems.append(
                f"{where}: action must be one of 'add', 'edit', 'delete'")
            continue
        if action == "delete":
            # A delete's id is a reference to the 'add' it cancels, not a
            # new identity, so it is exempt from the duplicate-id check.
            deletes.append({"id": ident, "action": "delete"})
            continue
        if ident in seen_ids:
            problems.append(f"{where}: duplicate manual event id")
            continue
        seen_ids.add(ident)
        if action == "add":
            t = _check_time(entry.get("time"), where, match0, match1, problems)
            killer = _ident(entry.get("killer"), "killer", where, problems)
            victim = _ident(entry.get("victim"), "victim", where, problems)
            assisters = entry.get("assisters", [])
            if not isinstance(assisters, list):
                problems.append(f"{where}: assisters must be a list")
                assisters = None
            elif any(_ident(a, "assister", where, problems) is None
                     for a in assisters):
                assisters = None
            if t is None or killer is None or victim is None \
                    or assisters is None:
                continue
            if t in seen_times:
                problems.append(
                    f"{where}: time {t} duplicates manual event "
                    f"{seen_times[t]!r} (duplicate times are rejected)")
                continue
            seen_times[t] = ident
            timed.append({"id": ident, "action": "add", "time": t,
                          "killer": killer, "victim": victim,
                          "assisters": list(assisters),
                          "source": "manual"})
            continue
        # action == "edit"
        event_id = entry.get("event_id")
        if type(event_id) is not int or event_id < 0:
            problems.append(
                f"{where}: event_id must be a non-negative integer")
            continue
        t = _check_time(entry.get("time"), where, match0, match1, problems)
        original = entry.get("original_time")
        if original is not None and not _is_number(original):
            problems.append(f"{where}: original_time must be a finite number")
            continue
        if t is None:
            continue
        if t in seen_times:
            problems.append(
                f"{where}: time {t} duplicates manual event "
                f"{seen_times[t]!r} (duplicate times are rejected)")
            continue
        seen_times[t] = ident
        timed.append({"id": ident, "action": "edit", "event_id": event_id,
                      "time": t,
                      "original_time": float(original)
                      if original is not None else None,
                      "source": "manual_edit"})

    # A delete must name an 'add' in the same payload.
    valid_deletes = []
    for entry in deletes:
        if entry["id"] not in add_ids:
            problems.append(
                f"manual event {entry['id']!r}: delete targets unknown "
                "manual event id (no 'add' with that id in this file)")
        else:
            valid_deletes.append(entry)

    # Warn when two manual adds are the same killer/victim within 1.5s:
    # planner.impacts would silently drop the later one.
    adds = [e for e in timed if e["action"] == "add"]
    for i, first in enumerate(adds):
        for second in adds[i + 1:]:
            if _norm_name(first["killer"]) == _norm_name(second["killer"]) \
                    and _norm_name(first["victim"]) == _norm_name(second["victim"]) \
                    and abs(first["time"] - second["time"]) <= PAIR_WINDOW:
                warnings.append(
                    f"manual events {first['id']!r} and {second['id']!r} "
                    "are the same killer/victim within 1.5s; "
                    "planner.impacts will drop the later one")

    timed.sort(key=lambda e: e["time"])
    return Validation(timed + valid_deletes, problems, warnings)


def merge_events(scanner_events, manual_entries):
    """Merge validated manual entries with scanner normalized events.

    scanner_events: normalized scanner dicts (event_id/time/killer/victim/
    assisters, as produced by project.scan_rows). Never mutated.
    manual_entries: validated manual entries (from validate_manual_events).

    Returns the merged normalized list, time-ordered. Manual adds get
    ``"source": "manual"`` and an event_id from 1_000_000+ (collision-checked
    against scanner ids). Edits replace the target scanner event's time and
    get ``"source": "manual_edit"`` plus ``"original_time"``. Deletes remove
    the manual event with the matching id. Raises ManualEventError on a
    duplicate time against a scanner event, an unknown edit target, a stale
    edit (original_time mismatch), or an unknown delete target.
    """
    if not isinstance(scanner_events, list):
        raise ManualEventError("scanner events must be a list")
    if not isinstance(manual_entries, list):
        raise ManualEventError("manual entries must be a list")

    # Copy scanner events; never mutate the caller's list or dicts.
    merged = []
    scanner_by_id = {}
    for raw in scanner_events:
        if not isinstance(raw, dict):
            raise ManualEventError("scanner event is not an object")
        row = dict(raw)
        if isinstance(row.get("assisters"), list):
            row["assisters"] = list(row["assisters"])
        merged.append(row)
        event_id = row.get("event_id")
        if type(event_id) is int and event_id >= 0:
            scanner_by_id[event_id] = row

    for entry in manual_entries:
        if not isinstance(entry, dict) or entry.get("action") not in ACTIONS:
            raise ManualEventError(
                f"manual entry is not a validated add/edit/delete: {entry!r}")

    adds = [e for e in manual_entries if e["action"] == "add"]
    edits = [e for e in manual_entries if e["action"] == "edit"]
    deletes = [e for e in manual_entries if e["action"] == "delete"]

    add_ids = {e.get("id") for e in adds if isinstance(e.get("id"), str)}
    delete_ids = set()
    for entry in deletes:
        target = entry.get("id")
        if not isinstance(target, str) or not target:
            raise ManualEventError("delete entry needs a non-empty string id")
        if target not in add_ids:
            raise ManualEventError(
                f"delete targets unknown manual event id {target!r}")
        delete_ids.add(target)

    # Times already taken by scanner events, except the events being edited
    # (their times are replaced, so their old times free up).
    edited_ids = set()
    for entry in edits:
        event_id = entry.get("event_id")
        if type(event_id) is not int or event_id < 0:
            raise ManualEventError(
                f"edit {entry.get('id')!r}: event_id must be a "
                "non-negative integer")
        edited_ids.add(event_id)
    occupied = {}
    for row in merged:
        if row.get("event_id") in edited_ids:
            continue
        t = row.get("time")
        if _is_number(t):
            occupied.setdefault(float(t), row)

    # Apply edits to copies of the scanner events.
    for entry in edits:
        event_id = entry["event_id"]
        row = scanner_by_id.get(event_id)
        if row is None:
            raise ManualEventError(
                f"edit {entry.get('id')!r}: no scanner event with "
                f"event_id {event_id}")
        new_time = entry.get("time")
        if not _is_number(new_time):
            raise ManualEventError(
                f"edit {entry.get('id')!r}: time must be a finite number")
        new_time = float(new_time)
        if new_time in occupied:
            raise ManualEventError(
                f"edit {entry.get('id')!r}: time {new_time} duplicates "
                f"event {occupied[new_time].get('event_id')!r}")
        old_time = row.get("time")
        original = entry.get("original_time")
        if original is None:
            original = old_time
        elif not _is_number(original):
            raise ManualEventError(
                f"edit {entry.get('id')!r}: original_time must be a "
                "finite number")
        elif _is_number(old_time) and abs(float(original) - float(old_time)) > 1e-9:
            raise ManualEventError(
                f"edit {entry.get('id')!r}: original_time {original} does "
                f"not match scanner event {event_id} time {old_time} "
                "(stale edit)")
        row["time"] = new_time
        row["source"] = "manual_edit"
        row["original_time"] = float(original) if _is_number(original) \
            else original
        occupied[new_time] = row

    # Apply adds (skipping the ones a delete cancels).
    used_ids = set(scanner_by_id)
    next_id = MANUAL_ID_BASE
    for entry in adds:
        ident = entry.get("id")
        if ident in delete_ids:
            continue
        t = entry.get("time")
        if not _is_number(t):
            raise ManualEventError(
                f"manual event {ident!r}: time must be a finite number")
        t = float(t)
        if t in occupied:
            raise ManualEventError(
                f"manual event {ident!r}: time {t} duplicates event "
                f"{occupied[t].get('event_id')!r}")
        killer = entry.get("killer")
        victim = entry.get("victim")
        if not isinstance(killer, str) or not killer.strip() \
                or not isinstance(victim, str) or not victim.strip():
            raise ManualEventError(
                f"manual event {ident!r}: killer and victim must be "
                "non-empty strings")
        while next_id in used_ids:
            next_id += 1
        assigned = next_id
        used_ids.add(assigned)
        next_id += 1
        row = {"event_id": assigned, "time": t, "killer": killer.strip(),
               "victim": victim.strip(),
               "assisters": list(entry.get("assisters", [])),
               "source": "manual"}
        merged.append(row)
        occupied[t] = row

    merged.sort(key=lambda r: float(r["time"]) if _is_number(r.get("time"))
                else float("inf"))
    return merged
