"""Montage frame-domain plan -> existing record_one_clip argument contract.

Pure preparation only. No replay, recording, task or subprocess calls.
The host must own live-session identity, approval, exclusivity, and post-capture QA.
"""
from __future__ import annotations

from dataclasses import dataclass

from .planner import FPS, PlanError, Sync, number, norm

# Filming camera is chosen per kill scene (Aimin 2026-12-11: not a
# fixed camera; lolnam cinema moved beautifully in the Trial).
# third_cinema is avoided because it changes playback speed; every
# scene style here films at 1x with engine TargetLock.
STYLE = "lolnam_cinema"
SCENE_STYLES = ("lolnam_cinema", "third", "cinema_top")

# Trial Lolnam presets (core/effects.py): the smooth preset's gentle
# arc/dolly with the smooth motion profile is the base; the finale
# uses the standard preset's stronger move.  The previous capture
# template used style=third with motion_arc=0/motion_dolly=0, which
# left only the planner keyframe yaw to move the camera in a short
# clip -- a jerky combination.
# Gallery 20261020 drive parameters (core/effects.py presets), the
# combination Aimin measured as comparatively smooth on the PC:
# Lolnam smooth = arc 8 / dolly 2 / smooth / natural, Lolnam cinema
# (finale) = arc 14 / dolly 5 / auto / standard.  Halving these
# (fix12) made the move too small to read as an orbit; the Gallery
# values are the proven ones, so they are used as-is.
_SCENE_PARAMS = {
    "lolnam_cinema": {"motion_arc": 8.0, "motion_dolly": 2.0,
                      "motion_profile": "smooth", "intensity": "natural",
                      "yaw_rate_max_deg_s": 2.5, "pitch_rate_max_deg_s": 2.5},
    "third": {"motion_arc": 6.0, "motion_dolly": 2.0,
              "motion_profile": "smooth", "intensity": "natural",
                      "yaw_rate_max_deg_s": 2.5, "pitch_rate_max_deg_s": 2.5},
    "cinema_top": {"motion_arc": 5.0, "motion_dolly": 2.0,
                   "motion_profile": "smooth", "intensity": "natural",
                      "yaw_rate_max_deg_s": 2.5, "pitch_rate_max_deg_s": 2.5},
}
# fix72 (Qwen): stronger finale push-in.  Qwen's third_dist
# 800 conflicts with the fix49 PC measurement (820 too close,
# victim left frame), so 950; arc 15 stays under the angular
# cap logic, dolly 6, lower elevation 35.
_FINALE_PARAMS = {"motion_arc": 15.0, "motion_dolly": 6.0,
                  "motion_profile": "auto", "intensity": "standard",
                  "third_dist": 950.0, "third_elev": 35.0,
                  "yaw_rate_max_deg_s": 2.5,
                  "pitch_rate_max_deg_s": 2.5}

# Janetto-style smoothness (research/janetto-camera-analysis.md):
# the orbit's mean angular speed stays at or below about 2.5 deg/s.
# The lolnam orbit travels arc degrees out and back over the shot,
# so mean speed = 2*arc/shot_seconds; short shots therefore get a
# smaller arc automatically, while the long finale tail can carry
# the larger Gallery arc.  Direction is always the same sign --
# consecutive scenes never reverse the orbit.
ANGULAR_SPEED_CAP = 2.5

# Per-scene expression variety (Aimin 2026-12-11: same expression
# every scene is monotonous).  Deterministic cycle by scene index:
# orbit-led, dolly-led, orbit-strong, quiet follow.  Direction and
# the angular-speed cap are not part of the cycle.
_SCENE_VARIATIONS = (
    {"arc_scale": 1.0, "dolly_scale": 1.0, "label": "ゆっくり回り込み"},
    {"arc_scale": 0.75, "dolly_scale": 1.6, "label": "寄り中心"},
    {"arc_scale": 1.15, "dolly_scale": 0.6, "label": "回り込み中心"},
    {"arc_scale": 0.6, "dolly_scale": 1.0, "label": "静かな追従"},
)


def choose_scene_camera(roles, span_seconds, is_finale, approved_styles,
                        scene_index=0, shot_seconds=None):
    """Pick the filming camera for one kill scene.

    Returns (style, template_params, reason).  Preference by scene:
    finale and single kills use lolnam cinema (smooth orbit),
    multi-kills use the closer third-person follow so successive
    kills stay framed, assist/death scenes use a widened third
    (below), and very long scenes use the wide manual top view.
    Only approved styles are
    chosen; with the legacy approval of ["third"] alone the result
    is third, exactly the previous behaviour.
    """
    roles = list(roles or ())
    kills = roles.count("kill")
    if is_finale:
        preference = ("lolnam_cinema", "third", "cinema_top")
        reason = "フィナーレのためlolnamシネマ（回り込み＋キル後に引いてフェードアウト）"
    elif kills >= 2:
        preference = ("third", "lolnam_cinema", "cinema_top")
        reason = f"マルチキル（{kills}キル）のため寄りの三人称追従"
    elif span_seconds is not None and span_seconds > 5.0:
        preference = ("cinema_top", "lolnam_cinema", "third")
        reason = "長い場面のため広い手動カメラ（上からの視点）"
    elif kills == 1:
        preference = ("lolnam_cinema", "third", "cinema_top")
        reason = "単独キルのためlolnamシネマ（滑らかな回り込み）"
    else:
        preference = ("third", "lolnam_cinema", "cinema_top")
        reason = ("アシスト／デス場面のため広めの三人称追従"
                  "（キラーと被害者を画角に入れる）")
    approved = [s for s in (approved_styles or ()) if s in SCENE_STYLES]
    style = next((s for s in preference if s in approved), None)
    _need(style is not None, "side-specific 1x camera approval required")
    params = dict(_FINALE_PARAMS if (is_finale and style == "lolnam_cinema")
                  else _SCENE_PARAMS[style])
    if kills == 0 and not is_finale:
        # Assist/death scene: the camera locks onto the target
        # (the assister, or the victim), but the kill moment is
        # the killer -> victim pair, who may sit at the frame edge
        # or outside a close follow.  Pull the camera back and up
        # (third_dist 950 -> 1500, elevation 28 -> 38 degrees) so
        # the pair is far more likely to be in frame during the
        # cutaway; the kill instant itself is additionally
        # protected on the original gameplay footage
        # (-1.2/+1.4s).  A hard guarantee is not possible here:
        # event records carry no champion coordinates, so the
        # camera cannot be aimed at the killer/victim midpoint
        # without a live-position read at filming time.
        params.update({"third_dist": 1250.0, "third_elev": 44.0,
                       "dist_scale": 1.0})
    if style != preference[0]:
        reason += f"（{preference[0]}未承認のため{style}）"
    if not is_finale:
        variation = _SCENE_VARIATIONS[
            int(scene_index or 0) % len(_SCENE_VARIATIONS)]
        params["motion_arc"] = round(
            params["motion_arc"] * variation["arc_scale"], 2)
        params["motion_dolly"] = round(
            params["motion_dolly"] * variation["dolly_scale"], 2)
        reason += f"・{variation['label']}"
    if shot_seconds:
        # Mean angular-speed cap; see ANGULAR_SPEED_CAP.  Without a
        # shot length (legacy callers/tests) the Gallery values are
        # returned unchanged.
        window = max(1.0, min(float(shot_seconds), 8.0))
        arc_cap = ANGULAR_SPEED_CAP * window / 2.0
        if params["motion_arc"] > arc_cap:
            params["motion_arc"] = round(arc_cap, 2)
            reason += f"・角速度上限で回り込み{params['motion_arc']:.1f}°"
    return style, params, reason
TIME_EPS = 0.00002
# Same tolerance as the combined same-match verification and
# live_capture.match_scan: two separate scans of the same replay can
# differ by small time differences (measured max 0.139s on PC) and
# use different event ID spaces.  Pair by order/killer/victim and
# allow up to 0.5s; assist-only differences do not stop filming.
EVENT_TIME_TOLERANCE = 0.5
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
    # Clip-folder shots carry file-local source frames (clip or full
    # recording), so the virtual identity sync cannot map them.
    # Their match window is derived from the events themselves and
    # validated for internal consistency below.
    file_local = shot.get("source_kind") in ("clip", "full")
    if file_local:
        ev0 = (shot.get("events") or [{}])[0]
        t0 = number(ev0.get("match_time"), "event time")
        sf0 = _int(ev0.get("source_frame"), "source frame")
        start = t0 - (sf0 - a) / FPS
        end = start + (b - a) / FPS
    else:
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
              (file_local or abs(sync.to_video(t)*FPS-sf) <= .500001) and
              abs((t-start)*FPS-(sf-a)) <= 1, "撮影計画HOLD：イベント時刻と撮影区間が合いません。素材を読み込み直して再制作してください")
        if eid == shot.get("anchor_event") and of == shot.get("anchor_output"):
            anchor = True
        event_ids.append(eid); event_times.append(t); roles.append(role); prev = t
    _need(anchor, "撮影計画HOLD：基準キルがイベント一覧にありません。素材を読み込み直して再制作してください")

    camera = shot.get("camera")
    _need(isinstance(camera, dict) and camera.get("status") == "PLANNED_NOT_CAPTURED" and
          camera.get("style") == "third_cinema" and camera.get("target_lock") is True,
          "unsupported camera proposal")
    # File-local (clip/full) windows are frame-quantised, so the
    # camera window may differ by up to one frame from the derived
    # window; the legacy sync path stays exact.
    camera_tol = 1.0 / FPS if file_local else TIME_EPS
    for key, expected in (("first_event_match_time", event_times[0]),
                          ("capture_start_match_time", start),
                          ("capture_end_match_time", end)):
        actual = number(camera.get(key), key)
        _need(abs(actual - expected) <= camera_tol,
              "撮影計画HOLD：カメラ時刻とショット区間が合いません"
              f"（{key} 実測{actual:.3f}秒／期待{expected:.3f}秒、"
              f"差{actual - expected:+.3f}秒、許容±{camera_tol:.3f}秒）。"
              "素材を読み込み直して再制作してください")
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
            "scene_keyframes": keys, "style": None,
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
    style: str = STYLE
    camera_reason: str = ""


# Parameter overrides an extra multi-angle take may carry
# (multiangle.ANGLE_DEFS).  Anything else is refused: an angle is
# a viewpoint variant of an approved style, never a new camera
# program smuggled through the params dict.
_ANGLE_PARAM_RANGES = {
    "motion_arc": (-30.0, 30.0), "motion_dolly": (-20.0, 20.0),
    "third_dist": (300.0, 3000.0), "third_elev": (5.0, 80.0),
    "dist_scale": (0.3, 2.0),
    # Direction variants (Aimin 2026-12-12, camera-direction
    # research): azimuth offset / sweep and start->end elevation
    # and distance factors.  third_yaw reaches both filming
    # paths (Template.third_yaw); the time-varying four are
    # realised by sequence_capture.DirectionalPlan.
    "third_yaw": (-180.0, 180.0), "yaw_sweep": (-90.0, 90.0),
    "elev_start": (5.0, 80.0), "elev_end": (5.0, 80.0),
    "dist_start": (0.4, 2.5), "dist_end": (0.4, 2.5),
}
# Side-tracking sweep speed cap for extra angles.  The normal
# take keeps the 2.5deg/s orbit cap; a left-to-right tracking
# shot must actually travel, so its sweep may run faster, but
# still bounded so it cannot whip.
ANGLE_SWEEP_SPEED_CAP = 8.0  # deg/s
_ANGLE_PARAM_ENUMS = {
    "motion_profile": ("smooth", "auto", "cinematic", "dynamic"),
    "intensity": ("natural", "standard", "strong"),
}


def _validated_angle_params(angle_params):
    if angle_params is None:
        return {}
    _need(isinstance(angle_params, dict), "複数視点のカメラ設定が不正です")
    out = {}
    for key, value in angle_params.items():
        if key in _ANGLE_PARAM_RANGES:
            lo, hi = _ANGLE_PARAM_RANGES[key]
            value = number(value, key)
            _need(lo <= value <= hi,
                  f"複数視点のカメラ設定が範囲外です: {key}")
            out[key] = value
        elif key in _ANGLE_PARAM_ENUMS:
            _need(value in _ANGLE_PARAM_ENUMS[key],
                  f"複数視点のカメラ設定が不正です: {key}")
            out[key] = value
        else:
            raise PlanError(f"複数視点では使えないカメラ設定です: {key}")
    return out


def bind_capture_arguments(shot, sync, source_events, scan, player, aliases, approved, excluded=(), *,
                           same_replay_confirmed=False, is_finale=False,
                           angle_style=None, angle_params=None):
    """Translate into the actual legacy Template / Kill types, after caller evidence.

    same_replay_confirmed is explicit caller evidence, not an identity check.
    Caller must recheck live replay, target uniqueness, side approval, audio
    factory, exclusive execution and user authorization at execution time.
    No direct route to record_one_clip exists here.

    angle_style / angle_params (multi-angle extra takes): film
    this same shot from the named viewpoint instead of the
    scene-chosen camera.  The style must be one of the approved
    scene styles for the player's side (the same ledger the
    normal take uses) and still passes decide_camera; params are
    validated overrides on that style's scene parameters.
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
    _need(isinstance(allowed, (list, tuple)) and
          any(s in SCENE_STYLES for s in allowed),
          "side-specific 1x camera approval required")
    excluded_set = {x for x in excluded if isinstance(x, str)} \
        if isinstance(excluded, (list, tuple, set)) else set()
    _need(isinstance(excluded, (list, tuple, set)),
          "camera excluded or invalid exclusion ledger")
    approved_styles = [s for s in allowed
                       if s in SCENE_STYLES and s not in excluded_set
                       and side+":"+s not in excluded_set]
    _need(bool(approved_styles), "camera excluded or invalid exclusion ledger")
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
    event_index(scan.events)  # duplicate live IDs still stop here
    # Pair source and live events by time order (not event_id), the
    # same criteria as match_scan: killer/victim must match and the
    # time difference must be within EVENT_TIME_TOLERANCE.  Assist
    # differences alone do not stop filming.
    def checked(rows, label):
        out = []
        for row in rows:
            identity(row)
            out.append((number(row.get("time"), label), row))
        return [row for _, row in sorted(out, key=lambda pair: pair[0])]

    source_rows = checked(source_events, "source event time")
    live_rows = checked(scan.events, "scan time")
    paired = {}
    if len(source_rows) == len(live_rows):
        paired = {id(a): b for a, b in zip(source_rows, live_rows)}
    used = set()
    kills = []
    names = player.aliases()
    for pos, (eid, t, role) in enumerate(
            zip(req["event_ids"], req["event_times"], req["event_roles"]), 1):
        prior = original.get(int(eid))
        _need(prior is not None,
              f"撮影対象イベント{pos}件目（ID {eid}）が元のイベント記録に"
              "ありません。素材を読み直してからもう一度試してください")
        prior_killer, prior_victim, _ = identity(prior)
        _need(abs(number(prior.get("time"), "source event time")-t)
              <= EVENT_TIME_TOLERANCE,
              f"撮影対象イベント{pos}件目（{prior['killer']}→{prior['victim']}）の"
              f"時刻が計画と{abs(number(prior.get('time'), 'source event time')-t):.3f}秒"
              "違います。素材を読み直してからもう一度試してください")
        row = paired.get(id(prior))
        if row is None:
            candidates = [r for r in live_rows if id(r) not in used
                          and identity(r)[:2] == (prior_killer, prior_victim)
                          and abs(number(r.get("time"), "scan time")-t)
                          <= EVENT_TIME_TOLERANCE]
            row = min(candidates,
                      key=lambda r: abs(number(r.get("time"), "scan time")-t),
                      default=None)
        _need(row is not None and id(row) not in used,
              f"撮影対象イベント{pos}件目（{prior['killer']}→{prior['victim']}、"
              f"{t:.2f}秒）に対応するキルが今のリプレイに見つかりません。"
              "同じ試合のリプレイを開いているか確認してください")
        used.add(id(row))
        killer, victim, assisters = row["killer"], row["victim"], row["assisters"]
        live_killer, live_victim, _ = identity(row)
        _need((live_killer, live_victim) == (prior_killer, prior_victim),
              f"撮影対象イベント{pos}件目のキラー／被害者が違います"
              f"（元{prior['killer']}→{prior['victim']}／"
              f"今{killer}→{victim}）。"
              "同じ試合のリプレイを開いているか確認してください")
        diff = abs(number(row.get("time"), "scan time")-t)
        _need(diff <= EVENT_TIME_TOLERANCE,
              f"撮影対象イベント{pos}件目（{killer}→{victim}）のキル時刻の差が"
              f"大きすぎます（{diff:.3f}秒）。"
              "同じ試合のリプレイを開いているか確認してください")
        actual = ("kill" if norm(killer) in names else "death" if norm(victim) in names else
                  "assist" if names.intersection(norm(a) for a in assisters) else "")
        # Assist notation can differ between scans; an assist-role
        # event whose killer/victim match is not stopped for that.
        _need(actual == role or role == "assist",
              f"撮影対象イベント{pos}件目（{killer}→{victim}）の対象との関係が"
              f"計画（{role}）と違います。"
              "対象の選択が合っているか確認してください")
        kills.append(Kill(int(row["event_id"]), t, killer, victim,
                          list(assisters), role=role))
    span = (max(k.time for k in kills) - min(k.time for k in kills)) if kills else 0.0
    try:
        scene_index = int(req["shot_id"].split("-")[-1]) - 1
    except (ValueError, IndexError):
        scene_index = 0
    style, params, reason = choose_scene_camera(
        req["event_roles"], span, is_finale, approved_styles,
        scene_index=scene_index,
        shot_seconds=req["expected_frames"] / FPS)
    # fix81: AI camera preset (resolved pre-filming in
    # auto_judgment.styles_for_plan) takes precedence over the
    # rule scene camera, but only inside the same guardrails:
    # approved-style ledger, validated param ranges, angular cap,
    # assist/death widening, decide_camera below.  An unapproved
    # or malformed AI camera silently keeps the rule camera.
    # Explicit multi-angle takes (angle_style) still win.
    ai_camera = shot.get("ai_camera") if isinstance(shot, dict) else None
    if angle_style is None and angle_params is None \
            and isinstance(ai_camera, dict):
        ai_style = ai_camera.get("style")
        if ai_style in SCENE_STYLES and ai_style in approved_styles:
            try:
                overrides = _validated_angle_params(
                    ai_camera.get("params"))
            except PlanError:
                overrides = None
            if overrides:
                style = ai_style
                params = dict(_FINALE_PARAMS
                              if (is_finale
                                  and style == "lolnam_cinema")
                              else _SCENE_PARAMS[style])
                if req["event_roles"].count("kill") == 0 \
                        and not is_finale \
                        and "third_dist" not in overrides:
                    params.update({"third_dist": 1250.0,
                                   "third_elev": 44.0,
                                   "dist_scale": 1.0})
                # Finale push stays at least as strong as the
                # proven finale params when AI chose a gentle
                # preset for the last shot.
                params.update(overrides)
                window = max(1.0, min(
                    req["expected_frames"] / FPS, 8.0))
                arc_cap = ANGULAR_SPEED_CAP * window / 2.0
                if abs(params["motion_arc"]) > arc_cap:
                    params["motion_arc"] = round(
                        arc_cap if params["motion_arc"] >= 0
                        else -arc_cap, 2)
                if "yaw_sweep" in params:
                    sweep_cap = ANGLE_SWEEP_SPEED_CAP * window
                    if abs(params["yaw_sweep"]) > sweep_cap:
                        params["yaw_sweep"] = round(
                            sweep_cap if params["yaw_sweep"] >= 0
                            else -sweep_cap, 2)
                reason = (
                    f"AIカメラ {ai_camera.get('preset')}"
                    + ("（回り込み方向を統一）"
                       if ai_camera.get("direction_unified")
                       else ""))
    if angle_style is not None or angle_params is not None:
        _need(angle_style in SCENE_STYLES
              and angle_style in approved_styles,
              "複数視点のカメラが承認済みスタイルにありません"
              f"（{angle_style}）")
        overrides = _validated_angle_params(angle_params)
        style = angle_style
        params = dict(_FINALE_PARAMS
                      if (is_finale and style == "lolnam_cinema")
                      else _SCENE_PARAMS[style])
        if req["event_roles"].count("kill") == 0 and not is_finale \
                and "third_dist" not in overrides:
            # Same widened framing as the normal assist/death take.
            params.update({"third_dist": 1250.0, "third_elev": 44.0,
                           "dist_scale": 1.0})
        params.update(overrides)
        # Angular-speed cap, sign preserved (reverse orbit).
        window = max(1.0, min(req["expected_frames"] / FPS, 8.0))
        arc_cap = ANGULAR_SPEED_CAP * window / 2.0
        if abs(params["motion_arc"]) > arc_cap:
            params["motion_arc"] = round(
                arc_cap if params["motion_arc"] >= 0 else -arc_cap, 2)
        # Side-tracking sweep cap, sign preserved (left-to-right
        # vs right-to-left); short shots sweep less, never whip.
        if "yaw_sweep" in params:
            sweep_cap = ANGLE_SWEEP_SPEED_CAP * window
            if abs(params["yaw_sweep"]) > sweep_cap:
                params["yaw_sweep"] = round(
                    sweep_cap if params["yaw_sweep"] >= 0
                    else -sweep_cap, 2)
        reason = f"複数視点カメラ（{style}）"
    decision = decide_camera("fixed_auto", player.team, style, (k.time for k in kills),
                             approved=approved, excluded=excluded)
    _need(decision.style == style and decision.mode == "fixed_auto" and not decision.fallback,
          "legacy camera selection differs")
    tpl = Template(name="Montage capture proposal", style=style,
                   intensity=params["intensity"],
                   camera_control_mode="fixed_auto", camera_side="auto", smart_composition=True,
                   scene_keyframes=req["scene_keyframes"], fps=FPS, capture_fps=FPS,
                   game_audio=True, motion_arc=params["motion_arc"],
                   motion_dolly=params["motion_dolly"],
                   motion_profile=params["motion_profile"],
                   # Wider framing (Aimin 2026-12-11: the 3D
                   # angle of view was unusable): 950 units /
                   # 28 degrees at FOV ~58 put the champion at
                   # the frame edge with terrain filling the
                   # shot.  1080 / 38 with the descent start (fix43 closer: 0026 target too small)
                   # (52 degrees, 1.5x distance) and the +8
                   # degree fixed-auto FOV keeps the target
                   # near centre with the fight around it.
                   third_dist=params.get("third_dist", 1080.0),  # fix49: back to pre-fix46 distance (Aimin: 820 was far too close, victim/foreground suffered)
                   third_elev=params.get("third_elev", 38.0),
                   # Azimuth offset (opposite side / side view):
                   # Template.third_yaw is honoured by the core
                   # camera in fixed_auto, so the conventional
                   # filming path gets the direction too.
                   third_yaw=params.get("third_yaw", 0.0),
                   dist_scale=params.get("dist_scale", 1.0),
                   smart_highlight_enabled=False,
                   highlight_pulse=0., encoder_policy="auto",
                   hide_hud=True, keep_champion_bars=False)  # fix48 default OFF; live_capture sets from hp_bars
    # Time-varying direction (rise/fall, dolly, side sweep) has
    # no Template field in core; carry the validated values on
    # the template for sequence_capture.make_camera_plan, which
    # wraps the plan in DirectionalPlan.  The conventional path
    # ignores them (static third_yaw/elev/dist still apply).
    for key in ("yaw_sweep", "elev_start", "elev_end",
                "dist_start", "dist_end"):
        if key in params:
            setattr(tpl, key, params[key])
    return CaptureArguments(req["shot_id"], req["start"], req["end"],
                            req["expected_frames"], tpl, tuple(kills),
                            style=style, camera_reason=reason)
