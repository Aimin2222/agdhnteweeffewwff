"""Montage frame-domain plan -> existing record_one_clip argument contract.

Pure preparation only. No replay, recording, task or subprocess calls.
The host must own live-session identity, approval, exclusivity, and post-capture QA.
"""
from __future__ import annotations

from dataclasses import dataclass

from .planner import FPS, PlanError, Sync, number, norm

# The existing third_cinema style changes playback speed. Use the existing
# third + fixed_auto path: dynamic relative keyframes, engine TargetLock, 1x.
STYLE = "third"
TIME_EPS = 0.00002
MAX_SHOTS = 200


def _need(ok, reason):
    if not ok:
        raise PlanError(reason)


def _int(value, label):
    _need(type(value) is int and value >= 0, label)
    return value


def _shot_request(shot, sync):
    """Validate selected frames and generated camera proposal before conversion."""
    _need(isinstance(sync, Sync) and isinstance(shot, dict), "invalid capture proposal")
    a, b, c, d = (_int(shot.get(k), k) for k in
                  ("source_start", "source_end", "output_start", "output_end"))
    _need(a < b and c < d and b-a == d-c, "invalid 1x shot interval")
    _need(sync.video0 <= a/FPS and b/FPS <= sync.video1, "shot extends outside sync anchors")
    start, end = sync.to_match(a/FPS), sync.to_match(b/FPS)
    _need(0 <= start < end and abs((end-start)*FPS-(d-c)) <= .5,
          "sync drift exceeds half a capture frame")
    shot_id = shot.get("shot_id")
    _need(isinstance(shot_id, str) and shot_id.startswith("shot-") and
          shot_id[5:].isascii() and shot_id[5:].isdigit() and len(shot_id) <= 16,
          "invalid shot ID")
    events = shot.get("events")
    _need(isinstance(events, (list, tuple)) and 1 <= len(events) <= 10000, "invalid capture events")
    event_ids, event_times, roles = [], [], []
    prev = start
    anchor = False
    for ev in events:
        _need(isinstance(ev, dict), "invalid event")
        eid = ev.get("id")
        _need(isinstance(eid, str) and eid.isascii() and eid.isdigit() and
              len(eid) <= 20 and str(int(eid)) == eid and eid not in event_ids, "duplicate or invalid event ID")
        t = number(ev.get("match_time"), "event time")
        sf = _int(ev.get("source_frame"), "source frame")
        of = _int(ev.get("output_frame"), "output frame")
        role = ev.get("role")
        _need(role in ("kill", "assist", "death"), "unsupported event role")
        _need(prev <= t < end and a <= sf < b and of == c+sf-a and
              abs(sync.to_video(t)*FPS-sf) <= .500001 and
              abs((t-start)*FPS-(sf-a)) <= 1, "event timing does not match capture")
        if eid == shot.get("anchor_event") and of == shot.get("anchor_output"):
            anchor = True
        event_ids.append(eid); event_times.append(t); roles.append(role); prev = t
    _need(anchor, "anchor does not match an event")

    camera = shot.get("camera")
    _need(isinstance(camera, dict) and camera.get("status") == "PLANNED_NOT_CAPTURED" and
          camera.get("style") == "third_cinema" and camera.get("target_lock") is True,
          "unsupported camera proposal")
    for key, expected in (("first_event_match_time", event_times[0]),
                          ("capture_start_match_time", start), ("capture_end_match_time", end)):
        _need(abs(number(camera.get(key), key)-expected) <= TIME_EPS,
              "camera and timeline disagree")
    markers = camera.get("scene_keyframes")
    _need(isinstance(markers, (list, tuple)) and 2 <= len(markers) <= 10002,
          "missing camera keyframes")
    keys = []
    for mark in markers:
        _need(isinstance(mark, dict) and set(mark) == {"time", "yaw", "zoom", "fov"},
              "unsupported keyframe fields")
        key = {k: number(mark[k], k) for k in ("time", "yaw", "zoom", "fov")}
        _need(start-TIME_EPS <= key["time"]+event_times[0] <= end+TIME_EPS and
              (not keys or key["time"]-keys[-1]["time"] >= .03998), "invalid keyframe time")
        _need(all(abs(key[k]) <= maxval for k, maxval in
                  (("yaw", 45), ("zoom", 12), ("fov", 7))), "keyframe outside supported range")
        if keys:
            dt = key["time"]-keys[-1]["time"]
            _need(all(abs(key[k]-keys[-1][k]) / dt <= limit for k,limit in
                      (("yaw", 90), ("zoom", 40), ("fov", 25))),
                  "keyframe average motion exceeds provisional safety envelope")
        keys.append(key)
    return {"shot_id": shot_id, "start": start, "end": end,
            "expected_frames": d-c, "event_ids": event_ids,
            "event_times": event_times, "event_roles": roles,
            "scene_keyframes": keys, "style": STYLE,
            "camera_control_mode": "fixed_auto", "playback_speed": 1.0,
            "capture_fps": FPS, "target_lock_required": True}


def draft_handoff(plan, sync, replay_registered):
    """Report per-shot eligibility without preventing recording-only preview."""
    _need(isinstance(plan, dict) and plan.get("schema") == "AC_MONTAGE_PLAN_V1" and
          plan.get("fps") == FPS, "invalid montage plan")
    shots = plan.get("shots")
    _need(isinstance(shots, list) and 1 <= len(shots) <= MAX_SHOTS, "invalid shot count")
    result = []
    for shot in shots:
        try:
            req = _shot_request(shot, sync)
            result.append({**req, "status": "WAIT_LIVE_EVIDENCE" if replay_registered else "WAIT_REPLAY"})
        except PlanError as exc:
            result.append({"shot_id": shot.get("shot_id") if isinstance(shot, dict) else None,
                           "status": "HOLD_CAPTURE_PROPOSAL", "reason": str(exc)})
    return {"schema": "AC_MONTAGE_CAPTURE_HANDOFF_V1", "status": "PLAN_ONLY_NOT_AUTHORIZED",
            "replay_registered": bool(replay_registered), "shots": result,
            "sync_anchors": {k: getattr(sync,k) for k in ("match0","video0","match1","video1")},
            "live_replay_identity": "NOT_VERIFIED", "visual_qa": "NOT_RUN",
            "recorded": False}


@dataclass(frozen=True)
class CaptureArguments:
    """In-memory arguments for the future host, not an execution permission."""
    shot_id: str
    start: float
    end: float
    expected_frames: int
    template: object
    kills: tuple


def bind_capture_arguments(shot, sync, source_events, scan, player, aliases, approved, excluded=(), *,
                           same_replay_confirmed=False):
    """Translate into the actual legacy Template / Kill types, after caller evidence.

    same_replay_confirmed is explicit caller evidence, not an identity check.
    Caller must recheck live replay, target uniqueness, side approval, audio
    factory, exclusive execution and user authorization at execution time.
    No direct route to record_one_clip exists here.
    """
    from core.effects import Template
    from core.players import Player
    from core.scanner import Kill, ScanResult
    from core.smart_camera_director import decide_camera

    req = _shot_request(shot, sync)
    _need(same_replay_confirmed is True, "same replay not confirmed")
    _need(isinstance(scan, ScanResult) and scan.complete is True and
          req["end"] <= number(scan.length, "replay length"), "complete matching replay scan required")
    _need(isinstance(player, Player) and player.team in ("ORDER", "CHAOS", "BLUE", "RED") and
          bool(player.selection_name or player.champion), "valid locked player and side required")
    _need(isinstance(aliases, (list, tuple)) and bool(aliases) and
          all(isinstance(a, str) and norm(a) in player.aliases() for a in aliases),
          "target aliases do not match selected player")
    side = "RED" if player.team in ("CHAOS", "RED") else "BLUE"
    allowed = approved.get(side, ()) if isinstance(approved, dict) else ()
    _need(isinstance(allowed, (list, tuple)) and STYLE in allowed, "side-specific 1x camera approval required")
    _need(isinstance(excluded, (list, tuple, set)) and all(isinstance(x, str) for x in excluded) and
          STYLE not in excluded and side+":"+STYLE not in excluded, "camera excluded or invalid exclusion ledger")
    # Validate the real live event contents. Do not pass guessed kills or
    # silently substitute the target. Scanner uses normalized ChampionKill rows.
    def event_index(rows):
        _need(isinstance(rows, list), "invalid scan events")
        index = {}
        for row in rows:
            _need(isinstance(row, dict), "invalid scan event")
            eid = _int(row.get("event_id"), "scan event ID")
            _need(eid not in index, "duplicate scan event ID")
            index[eid] = row
        return index

    def identity(row):
        killer, victim, assisters = row.get("killer"), row.get("victim"), row.get("assisters")
        _need(isinstance(killer, str) and bool(norm(killer)) and isinstance(victim, str) and
              bool(norm(victim)) and isinstance(assisters, list) and
              all(isinstance(a, str) and bool(norm(a)) for a in assisters), "malformed event")
        return norm(killer), norm(victim), sorted(norm(a) for a in assisters)

    original = event_index(source_events)
    index = event_index(scan.events)
    kills = []
    names = player.aliases()
    for eid, t, role in zip(req["event_ids"], req["event_times"], req["event_roles"]):
        row = index.get(int(eid))
        _need(row is not None and abs(number(row.get("time"), "scan time")-t) <= TIME_EPS,
              "live event ID or time differs")
        prior = original.get(int(eid))
        _need(prior is not None and abs(number(prior.get("time"), "source event time")-t) <= TIME_EPS and
              identity(prior) == identity(row), "source and live event participants differ")
        killer, victim, assisters = row["killer"], row["victim"], row["assisters"]
        actual = ("kill" if norm(killer) in names else "death" if norm(victim) in names else
                  "assist" if names.intersection(norm(a) for a in assisters) else "")
        _need(actual == role, "live event role differs")
        kills.append(Kill(int(eid), t, killer, victim, list(assisters), role=role))
    decision = decide_camera("fixed_auto", player.team, STYLE, (k.time for k in kills),
                             approved=approved, excluded=excluded)
    _need(decision.style == STYLE and decision.mode == "fixed_auto" and not decision.fallback,
          "legacy camera selection differs")
    tpl = Template(name="Montage capture proposal", style=STYLE, intensity="natural",
                   camera_control_mode="fixed_auto", camera_side="auto", smart_composition=True,
                   scene_keyframes=req["scene_keyframes"], fps=FPS, capture_fps=FPS,
                   game_audio=True, motion_arc=0., motion_dolly=0., smart_highlight_enabled=False,
                   highlight_pulse=0., encoder_policy="auto")
    return CaptureArguments(req["shot_id"], req["start"], req["end"], req["expected_frames"], tpl, tuple(kills))
