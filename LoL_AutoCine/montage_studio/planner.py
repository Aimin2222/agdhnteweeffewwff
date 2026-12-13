"""Deterministic frame-domain montage plan. Pure logic, no replay/API or media writes."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from math import isfinite
from typing import Iterable

from .climax import CLIMAX_WEIGHT

FPS = 60
SCHEMA = "AC_MONTAGE_PLAN_V1"

# Beat-alignment fallback (PC test 2026-12-11): when the first usable
# beat lands after the normal pre-roll window (fast song, but the
# intro beat detection starts late), every group used to be omitted
# because the output cursor never advanced, and production stopped
# with zero shots.  Tier B extends the pre-roll up to this many
# seconds before the group's first event, heavily score-penalised so
# a normal-window beat always wins.  Tier C builds a plain-timing
# shot with a warning instead of omitting the kill.
EXTENDED_PRE_SECONDS = 6.0
EXTENSION_PENALTY = 10000
# Finale linger cap (janetto analysis 2026-12-11): the last shot may
# run this long past its final kill for the slow ease-out tail.
FINALE_POST_SECONDS = 1.5  # fix54: end 1-1.5s after last kill (other-AI harsh review: finale tail was empty ground)
# Hard cap on one shot (fix26-14): a chained multi-kill group or a
# Tier C plain-timing fallback must never become a giant shot, and
# the plan as a whole must never run past the music section.
# Groups whose span cannot fit under the cap are split into
# consecutive shots; groups that no longer fit in the remaining
# music are omitted with a warning (production used to truncate
# them later anyway, after filming decisions were made).
MAX_SHOT_SECONDS = 12.0
MAX_SHOT_FRAMES = int(MAX_SHOT_SECONDS * FPS)


def importance_lengths(roles, preferences, is_finale=False):
    """(pre, post) seconds for one scene, scaled by importance.

    Aimin 2026-12-11: every shot the same length is monotonous --
    a great kill gets a longer shot, an ordinary one a shorter
    shot.  Multi-kills (2+ kill-role events) run longest, a single
    kill keeps the preference lengths, assist/death-only scenes
    run shortest.  The finale keeps its long-tail post cap
    (FINALE_POST_SECONDS) regardless; only its pre-roll scales.
    Pure function of the group's roles.
    """
    if roles is None or isinstance(roles, (str, bytes)):
        raise PlanError("場面の役割一覧が不正です")
    roles = list(roles)
    if not isinstance(preferences, Preferences):
        raise PlanError("制作設定（Preferences）が不正です")
    kills = roles.count("kill")
    # fix43 (0026 analysis): caps now span the 3.5-6.5s target
    # range; target_shot_seconds picks the actual length inside
    # them, so uniform ~4.7s shots no longer happen.
    if kills >= 3:
        pre_scale, post_scale = 1.25, 1.5
    elif kills == 2:
        pre_scale, post_scale = 1.15, 1.4
    elif kills == 1:
        pre_scale, post_scale = 1.05, 1.3
    else:
        pre_scale, post_scale = 0.675, 0.8
    pre = preferences.pre * pre_scale
    post = (FINALE_POST_SECONDS if is_finale
            else min(3.0, preferences.post * post_scale))
    return pre, post


def target_shot_seconds(roles, energy=0.5, index=0, is_finale=False):
    """Desired shot length 3.5-6.5s by importance (fix43).

    0026 measured 17/18 shots at 4.57-4.78s: beat scoring
    preferred the maximum pre/post every time.  Strong kills
    run long, ordinary kills follow music energy, assist/death
    scenes run shortest; a small deterministic cycle keeps even
    same-tier shots from landing identical.  The finale target
    is the top of the range (its linger tail may exceed it when
    material/music allow)."""
    roles = list(roles or ())
    kills = roles.count("kill")
    try:
        energy = float(energy)
    except (TypeError, ValueError):
        energy = 0.5
    if not isfinite(energy):
        energy = 0.5
    energy = max(0.0, min(1.0, energy))
    # fix46 harsh review: long takes (lolnam 15-30s scenes,
    # janetto 24s one-cut) -- fewer, longer shots.
    # fix54 density (Gemini/ChatGPT/Genspark/Claude harsh reviews:
    # ~85% of the 2113 replay-only cut was not kill action --
    # long lead-ins, travel between kills, 4.3s empty finale).
    # Shots tighten around the kill; match time still only moves
    # forward and the mixed version stays recording-main.
    if is_finale:
        target = 5.5
    elif kills >= 3:
        target = 6.5
    elif kills == 2:
        target = 5.8
    elif kills == 1:
        target = 3.8 + 0.9 * energy
    else:
        target = 3.5
    target += (-0.30, 0.20, -0.15, 0.30)[int(index or 0) % 4]
    return round(max(3.2, min(6.8, target)), 3)


class PlanError(ValueError):
    """An explicit HOLD, never a guess at missing event/beat evidence."""


def number(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise PlanError(f"{label}: finite number required")
    return float(value)


def frame(value: float) -> int:
    return round(number(value, "time") * FPS)


def ident(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise PlanError("invalid identifier")
    return value.strip()


def norm(value: str) -> str:
    return "".join(value.split()).casefold() if isinstance(value, str) else ""


@dataclass(frozen=True)
class Sync:
    """Two explicit match/recording anchors; refuse non-unit or unstable timebases."""
    match0: float
    video0: float
    match1: float
    video1: float

    def __post_init__(self):
        m0,v0,m1,v1 = (number(x,"sync") for x in (self.match0,self.video0,self.match1,self.video1))
        if min(m0,v0) < 0 or m1-m0 < 5 or v1-v0 <= 0:
            raise PlanError("need two ordered sync anchors at least 5 seconds apart")
        if not .995 <= (v1-v0)/(m1-m0) <= 1.005:
            raise PlanError("recording clock drift exceeds 0.5%; re-check anchors")

    def to_video(self, match_time):
        t = number(match_time,"event time")
        if not self.match0 <= t <= self.match1:
            raise PlanError("event outside verified sync anchors")
        return self.video0 + (t-self.match0)*(self.video1-self.video0)/(self.match1-self.match0)

    def to_match(self, video_time):
        return self.match0 + (video_time-self.video0)*(self.match1-self.match0)/(self.video1-self.video0)


@dataclass(frozen=True)
class Impact:
    event_id: str
    match_time: float
    video_frame: int
    role: str
    victim: str = ""
    killer: str = ""


def _beat_period(beat_frames) -> float | None:
    """Mean inter-beat gap in frames (None when fewer than two beats)."""
    if not beat_frames or len(beat_frames) < 2:
        return None
    diffs = [b - a for a, b in zip(beat_frames, beat_frames[1:]) if b > a]
    if not diffs:
        return None
    return sum(diffs) / len(diffs)


def impacts(events: Iterable[dict], aliases: Iterable[str], sync: Sync, total_frames: int,
              exclude_event_ids=None):
    """Use existing scanner's normalized ChampionKill events, not guessed vision labels.

    exclude_event_ids (optional): event ids (int or str) the user
    unchecked in the kill list. Those kills are skipped here, so they
    never enter the plan. The scanner export file itself is NOT
    filtered (the filming identity check needs the full match set);
    the exclusion is applied at the plan level only. An excluded
    event never enters the seen/pair dedup, so it cannot suppress a
    later kill with the same killer/victim pair.
    """
    if not isinstance(sync, Sync):
        raise PlanError("同期情報（Sync）が不正です")
    if type(total_frames) is not int or total_frames <= 0:
        raise PlanError("録画のフレーム数が不正です")
    if events is None or isinstance(events, (str, bytes, dict)):
        raise PlanError("イベント一覧が不正です")
    if aliases is None or isinstance(aliases, (str, bytes)):
        raise PlanError("対象プレイヤーの名前一覧が不正です")
    aliases = list(aliases)
    if not aliases or any(not isinstance(a, str) or not a.strip()
                           for a in aliases):
        raise PlanError("対象プレイヤーの名前が空です")
    names = {norm(x) for x in aliases if norm(x)}
    if not names:
        raise PlanError("target player alias required")
    excluded = set()
    if exclude_event_ids:
        if isinstance(exclude_event_ids, (str, bytes)):
            raise PlanError("除外イベントID一覧が不正です")
        for raw_id in exclude_event_ids:
            text = str(raw_id).strip()
            if text:
                excluded.add(text)
    seen = set()
    pairs = {}
    result = []
    events=list(events)
    if any(not isinstance(raw,dict) for raw in events):raise PlanError("invalid event row")
    for raw in sorted(events, key=lambda r: number(r.get("time"), "event time")):
        killer, victim = norm(raw.get("killer")), norm(raw.get("victim"))
        assists = raw.get("assisters", [])
        if not killer or not victim or not isinstance(assists, list) \
                or any(not isinstance(a, str) or not a.strip()
                       for a in assists):
            raise PlanError("malformed normalized ChampionKill")
        role = "kill" if killer in names else "death" if victim in names else "assist" if names.intersection(norm(a) for a in assists) else ""
        if not role:
            continue
        t = number(raw["time"],"event time")
        # A recording may cover only a known part of the match.
        if not sync.match0 <= t <= sync.match1:
            continue
        value=raw.get("event_id")
        if type(value) is not int or value<0:raise PlanError("valid scanner event id required")
        event_id=ident(str(value))
        if event_id in excluded:
            continue
        if event_id in seen:
            continue
        seen.add(event_id)
        pair = (killer,victim)
        if pair in pairs and t-pairs[pair] <= 1.5:
            continue
        pairs[pair] = t
        f = frame(sync.to_video(t))
        if not 0 <= f < total_frames:
            raise PlanError("mapped event outside recording")
        result.append(Impact(event_id,t,f,role,
                             victim=str(raw.get("victim") or ""),
                             killer=str(raw.get("killer") or "")))
    return result


@dataclass(frozen=True)
class Preferences:
    # Longer lead-in (Aimin 2026-12-12: 3-5s before the kill is
    # fine).  Single kill pre=4.0s, multi-kill 5.0s (x1.25),
    # assist/death-only 3.2s (x0.8) via importance_lengths.  The
    # planner clamps to available source/music, and clip sources
    # trim to the clip range, so a short material just shortens
    # the lead-in instead of failing.
    pre: float = 3.2  # fix54: shorter lead-in (density; was 5.0 fix46)
    # Short post-kill tail (Aimin 2026-12-12: about 1s after the
    # kill, then move to the next scene).  Importance scaling
    # still applies (multi-kill 1.5s, assist/death-only 0.8s);
    # only the finale keeps its long linger
    # (FINALE_POST_SECONDS in importance_lengths).
    post: float = 1.0
    group_gap: float = 2.2
    camera_intensity: float = .7
    grade: float = .28
    include_deaths: bool = False
    # Kill scenes only by default (Aimin 2026-12-11): assist scenes
    # enter the plan only when explicitly enabled.  The GUI checkbox
    # previously filtered only the kill list, not the plan, so
    # assists leaked into production.
    include_assists: bool = False

    def __post_init__(self):
        for name,lo,hi in (("pre",.5,5),("post",.5,3),("group_gap",.5,5),
                           ("camera_intensity",0,1),("grade",0,1)):
            if not lo <= number(getattr(self,name),name) <= hi:
                raise PlanError(f"{name}: outside supported range")
        if type(self.include_deaths) is not bool:
            raise PlanError("include_deaths must be boolean")
        if type(self.include_assists) is not bool:
            raise PlanError("include_assists must be boolean")


@dataclass(frozen=True)
class Shot:
    shot_id: str
    source_start: int
    source_end: int
    output_start: int
    output_end: int
    anchor_event: str
    anchor_output: int
    events: tuple[dict, ...]
    camera: dict
    grade: float
    # True only for the final shot whose anchor beat landed within
    # one beat period of the drop (climax alignment, design sec. 4).
    climax_aligned: bool = False
    # True for the final shot when it received the long janetto-style
    # tail (post-kill linger); render uses it for the slow fade-out.
    finale_tail: bool = False


def _camera(group, sync, start, end, intensity, energy, index,
            is_finale=False):
    """Existing CameraPlan.scene_keyframes schema: offsets relative to first kill.
    Request only; no visual or live world-coordinate claim.
    """
    first = group[0].match_time
    begin = sync.to_match(start/FPS)-first
    finish = sync.to_match(end/FPS)-first
    events = [e.match_time-first for e in group]
    multi = len(group)>1
    # Janetto-style direction consistency (2026-12-11 analysis): the
    # orbit direction never reverses between consecutive scenes.
    # Variety comes from the move size, which cycles per scene,
    # not from flipping direction every other shot.
    amp_cycle = (1.0, 0.7, 1.15, 0.85)
    amp = intensity*(.65+.35*energy)*(0.65 if multi else 1) \
        * amp_cycle[index % len(amp_cycle)]
    direction = 1
    # Bounded angles and zoom; leave visibility margin for multi-kill.
    yaw = direction*min(45., 35.*amp)
    zoom = min(12., 12.*amp)*(0.3 if multi else 1)
    fov = 2.+5.*amp if multi else -4.*amp
    points = [(begin, -yaw*.35, 0., 0.)]
    for j,t in enumerate(events):
        points.append((t, yaw*(.3+.7*(j+1)/len(events)), zoom, fov))
    if is_finale:
        # Finale pull-back (Aimin 2026-12-12): from the last
        # kill the camera dollies out through the linger --
        # keyframe zoom -12 widens the distance x1.12 (the
        # validated keyframe range) and FOV +5 opens the frame,
        # interpolated smoothly from the kill keyframe.  The
        # segment fade-out finishes the ending in render.
        points.append((finish,yaw*.65,-12.,5.))
    else:
        points.append((finish,yaw*.65,0.,0.))
    keys = []
    for t,y,z,f in points:
        if keys and t-keys[-1]["time"] < .04:
            continue
        keys.append({"time":round(t,5),"yaw":round(y,4),"zoom":round(z,4),"fov":round(f,4)})
    return {"status":"PLANNED_NOT_CAPTURED", "style":"third_cinema",
            "target_lock":True,"first_event_match_time":first,
            "capture_start_match_time":round(sync.to_match(start/FPS),5),
            "capture_end_match_time":round(sync.to_match(end/FPS),5),
            "scene_keyframes":keys,"speed_policy":"existing_calibrated_camera",
            "requires_windows_visual_qa":True}


def make_plan(events, sync: Sync, video_frames: int, beat_times, music_frames: int,
              preferences=Preferences(), energy_at=None, climax_frame=None,
              downbeat_times=None):
    """Chronological non-overlapping source groups; align peak impact to actual beat.
    Each shot is a continuous 1x stretch, no warping or synthetic frames.

    climax_frame (output frame of the drop, or None) pulls ONLY the
    final group's anchor beat towards the drop (climax-drop-design.md
    section 4). None means exactly the old behaviour. A climax_frame
    outside [0, music_frames) is ignored the same way (the drop is
    outside the selected music section, so the finale falls back to
    plain beat alignment). The final shot records "climax_aligned"
    when its anchor beat landed within one beat period of the drop.

    Beat-alignment fallback tiers, per group: (A) a beat inside the
    normal pre-roll window; (B) a beat reached by extending the
    pre-roll up to EXTENDED_PRE_SECONDS before the first event
    (score-penalised, so A always wins when it exists); (C) a
    plain-timing shot at the normal pre/post lengths when no beat
    fits at all.  Output shots always stay gapless (the cursor only
    advances by whole shots), so music sync is never broken by a
    gap.  Fallback use is reported in plan["warnings"] (Japanese,
    with the numbers) and plan["beat_alignment"]; production only
    stops when there is no kill to show or every kill sits on the
    recording edge where no shot can be cut.
    """
    if type(video_frames) is not int or type(music_frames) is not int \
            or min(video_frames, music_frames) <= 0:
        raise PlanError("映像または楽曲の長さが不正です")
    if not isinstance(sync, Sync):
        raise PlanError("同期情報（Sync）が不正です")
    if not isinstance(preferences, Preferences):
        raise PlanError("制作設定（Preferences）が不正です")
    if events is None or isinstance(events, (str, bytes, dict)):
        raise PlanError("キルイベント一覧が不正です")
    events = list(events)
    if beat_times is None or isinstance(beat_times, (str, bytes, dict)):
        raise PlanError("ビート一覧が不正です（空の場合は空リストにしてください）")
    beat_times = list(beat_times)
    for beat in beat_times:
        number(beat, "beat time")
        if beat < 0:
            raise PlanError("ビート時刻が負です")
    if climax_frame is not None:
        climax_frame = int(round(number(climax_frame, "climax frame")))
    use_climax = (climax_frame is not None
                  and 0 <= climax_frame < music_frames)
    if not all(isinstance(e,Impact) and type(e.video_frame) is int
               and 0<=e.video_frame<video_frames
               and isinstance(e.event_id, str) and e.event_id.strip()
               and e.role in ("kill", "death", "assist")
               for e in events):
        raise PlanError("キルの位置が録画の範囲外です")
    for e in events:
        number(e.match_time, "event time")
    # fix48 sync precision: picture leads the hit by 1 frame
    # (CS practice; kill frame placed 1 frame before the
    # measured attack reads as synchronous).
    raw_beat_frames = sorted(set(frame(x) for x in beat_times))
    beats = sorted({max(0, b - 1) for b in raw_beat_frames})
    beats = [b for b in beats if 0 <= b < music_frames]
    # Optional Beat This! downbeats (bar heads).  Absent/invalid input
    # is exactly the old behaviour; valid downbeats only bias the
    # existing beat-choice score, never move a kill off a beat.
    downbeats = []
    if downbeat_times is not None:
        if isinstance(downbeat_times, (str, bytes, dict)):
            raise PlanError("ダウンビート一覧が不正です")
        for downbeat in downbeat_times:
            number(downbeat, "downbeat time")
            if downbeat < 0:
                raise PlanError("ダウンビート時刻が負です")
        downbeats = sorted({frame(x) for x in downbeat_times})
        downbeats = [b for b in downbeats if 0 <= b < music_frames]
    downbeat_set = set(downbeats)
    beat_period = _beat_period(beats)
    selected = sorted((e for e in events
                       if (preferences.include_deaths or e.role!="death")
                       and (preferences.include_assists or e.role!="assist")),
                      key=lambda e:e.video_frame)
    music_seconds = music_frames / FPS
    first_beat_seconds = beats[0] / FPS if beats else None
    if not selected:
        raise PlanError(
            f"対象のキルが0件のため制作できません（イベント{len(events)}件／"
            f"ビート{len(beats)}個／楽曲区間{music_seconds:.1f}秒）。"
            "対象とキルの選択を確認してください")
    groups = []
    for e in selected:
        if groups and e.video_frame-groups[-1][-1].video_frame <= frame(preferences.group_gap):
            groups[-1].append(e)
        else:
            groups.append([e])
    # Split a chained group whose span alone cannot fit under the
    # shot cap (fix26-14): consecutive sub-shots keep every kill on
    # screen instead of one giant shot. The span budget leaves room
    # for the normal pre/post rolls inside MAX_SHOT_FRAMES.
    span_budget = MAX_SHOT_FRAMES - frame(preferences.pre) \
        - frame(max(preferences.post, 1.6))
    split_groups = []
    split_hi_caps = {}
    for group in groups:
        chunk = [group[0]]
        for e in group[1:]:
            if e.video_frame - chunk[0].video_frame > span_budget:
                # The head chunk must end before the next chunk's
                # first kill (source ranges never overlap), sharing
                # the gap between the boundary kills.
                gap = e.video_frame - chunk[-1].video_frame
                split_hi_caps[len(split_groups)] = \
                    chunk[-1].video_frame + max(1, gap // 2)
                split_groups.append(chunk)
                chunk = [e]
            else:
                chunk.append(e)
        split_groups.append(chunk)
    groups = split_groups
    # fix48 wave composition (Valorant/CS): open with the
    # second-best scene, close with the best.  Strength = kills
    # weighted over assists/deaths.  Only with >=3 scenes.
    # Central decision: reordering conflicts with the standing
    # policy that match time only moves forward, so the reorder
    # itself is DISABLED -- groups stay in match-time order and
    # only the would-be wave order is recorded for diagnostics.
    wave_order = None
    if len(groups) >= 3:
        def _strength(group):
            return (2.0 * sum(1 for e in group if e.role == "kill")
                    + 0.5 * sum(1 for e in group if e.role == "assist")
                    - 1.0 * sum(1 for e in group if e.role == "death")
                    + 0.01 * len(group))
        ranked = sorted(range(len(groups)),
                        key=lambda i: (_strength(groups[i]), i))
        best, second = ranked[-1], ranked[-2]
        order = [second] + [i for i in range(len(groups))
                            if i not in (best, second)] + [best]
        wave_order = {"opening_group": second,
                      "closing_group": best,
                      "order": order,
                      "applied": False,
                      "reason": "match time moves forward only; "
                                "wave reorder recorded, not applied",
                      "strengths": [round(_strength(g), 3)
                                    for g in groups]}
    shots=[]; omitted=[]; cursor=0; prev_source_end=0
    used_source_intervals=[]
    music_omitted = []
    aligned_shots=[]; extended_shots=[]; unaligned_shots=[]
    unaligned_event_ids=[]; max_extended_pre=0.0
    for i,group in enumerate(groups):
        # Prefer final kill for a combo payoff; all events remain represented.
        anchor = next((x for x in reversed(group) if x.role=="kill"),group[-1])
        first,last=group[0].video_frame,group[-1].video_frame
        is_last_group = i == len(groups) - 1
        # Shot length scales with scene importance (multi-kill
        # longest, assist/death-only shortest; finale tail kept).
        pre_seconds, post_cap = importance_lengths(
            [e.role for e in group], preferences,
            is_finale=is_last_group)
        # Wave order may revisit earlier match time; never let
        # source ranges overlap (same moment twice).
        _prev_end=max([b for a,b in used_source_intervals
                       if b<=first] or [0])
        lo=max(0,_prev_end,first-frame(pre_seconds))
        # Finale long tail (janetto analysis: ~6s linger after the
        # climax): the final group may run up to FINALE_POST_SECONDS
        # past its last kill when the recording and the music section
        # allow it; shorter material simply gives a shorter tail.
        # (post_cap already carries the finale tail / importance
        # scaling from importance_lengths above.)
        # Never plan past the verified sync anchors: filming
        # validation rejects shots outside them, and a finale tail
        # must not turn the last shot unfilmable.
        _next_start=min([a for a,b in used_source_intervals
                         if a>=last] or [video_frames])
        hi=min(video_frames,frame(sync.video1),last+frame(post_cap),
               _next_start)
        if i in split_hi_caps:
            hi=min(hi,split_hi_caps[i])
        if first<lo or hi<=last:
            omitted.extend(e.event_id for e in group);continue
        # The kill itself must be on screen with room around it
        # (Aimin 2026-12-11: the kill scene was not visible): keep at
        # least ~1s of footage on each side of the group whenever
        # the recording allows, instead of letting beat alignment
        # push the kill to a shot edge.
        min_before=anchor.video_frame-first+min(frame(1.0),first-lo)
        max_before=anchor.video_frame-lo
        min_after=last-anchor.video_frame+min(frame(1.0),hi-last)
        max_after=hi-anchor.video_frame
        # Tier B reach: pre-roll extended up to EXTENDED_PRE_SECONDS
        # before the group's first event, never overlapping the
        # previous shot's source range.
        lo_ext=max(0,_prev_end,first-frame(EXTENDED_PRE_SECONDS))
        max_before_ext=max(max_before,anchor.video_frame-lo_ext)
        # Music cap (fix26-14): never plan past the music section.
        # Hard minimums keep every event of the group inside the
        # shot; the ~1s protection (min_before/min_after) is shrunk
        # only when the remaining music forces it.
        hard_before = anchor.video_frame - first + 1
        hard_after = last - anchor.video_frame + 1
        remaining = music_frames - cursor
        if remaining < min_before + min_after:
            # This and every later group no longer fit in the music.
            for rest in groups[i:]:
                music_omitted.extend(e.event_id for e in rest)
            break
        # fix43: desired length for this scene (importance +
        # music energy at the approximate anchor + cycle).
        if energy_at is not None and not callable(energy_at):
            raise PlanError("楽曲エネルギー関数が不正です")
        _hint = number(energy_at((cursor+frame(3.0))/FPS),
                       "music energy") if energy_at else .5
        _hint = max(0., min(1., _hint))
        _roles = [e.role for e in group]
        _target = frame(target_shot_seconds(
            _roles, _hint, i, is_finale=is_last_group))
        _kills = _roles.count("kill")
        _post_want = frame(FINALE_POST_SECONDS if is_last_group
                           else 1.2 if _kills >= 2
                           else 1.0 if _kills == 1 else 0.8)
        _before_want = max(min_before, _target - _post_want)
        opts=[]
        if len(beats)>=3:
            for b in beats:
                before=b-cursor
                if before<min_before: continue
                if before>max_before_ext: break
                ends=[z for z in beats if b+min_after<=z<=b+max_after and z>cursor]
                if not ends:
                    # Last/source-edge shot may end off-beat, but the impact remains on beat.
                    ends=[min(music_frames,b+max_after)]
                for end in ends:
                    if end-b<min_after or end-cursor<frame(.7) or end>music_frames:continue
                    if end-cursor>MAX_SHOT_FRAMES:continue
                    score=(2.0*abs((end-cursor)-_target)
                           + abs(before-_before_want)
                           + 0.5*abs((end-b)-_post_want))
                    if downbeat_set:
                        # Bar-head anchors read as musical phrases.
                        # The finale gets the strongest pull (drop on
                        # a downbeat); ordinary shots a smaller one.
                        if b in downbeat_set:
                            score -= 90 if i == len(groups) - 1 else 30
                        # Prefer shot lengths spanning whole bars:
                        # ending on a downbeat, or a duration close
                        # to a multiple of four beats.
                        if end in downbeat_set:
                            score -= 24
                        if beat_period:
                            bar = 4 * beat_period
                            remainder = (end - cursor) % bar
                            score += min(remainder, bar - remainder) * 0.08
                    if before>max_before:
                        # Tier B: only when no normal-window beat fits.
                        score+=EXTENSION_PENALTY+4*(before-max_before)
                    if i == len(groups) - 1 and use_climax:
                        # Finale only: pull the anchor beat towards the drop.
                        score += CLIMAX_WEIGHT * abs(b - climax_frame)
                    opts.append((score,b,end))
        if opts:
            _,b,end=min(opts)
            extended = (b-cursor) > max_before
        else:
            # Tier C: plain timing at the normal pre/post lengths.
            # The kill is shown even though it cannot land on a beat;
            # the warning below says so with the numbers.
            before=min(max_before,max(min_before,_before_want))
            after=min(max_after,max(min_after,_post_want))
            # Cap by both the shot maximum and the remaining music
            # (fix26-14): shrink the tail first (a shorter finale
            # linger still beats none), then the pre-roll, down to
            # the hard minimums that keep the kill on screen. The
            # remaining-music check above guarantees the hard
            # minimums fit, so this shot always ends inside the
            # music and under MAX_SHOT_FRAMES.
            cap=min(MAX_SHOT_FRAMES,remaining)
            if before+after>cap:
                after=max(min_after,cap-before)
            if before+after>cap:
                before=max(min_before,cap-after)
            if before+after>cap:
                # Only reachable when the group span itself is near
                # the cap: shrink the ~1s protection, never the
                # events themselves (hard_before/hard_after).
                after=max(hard_after,cap-before)
                before=cap-after
            b=cursor+before; end=b+after; extended=False
        start=anchor.video_frame-(b-cursor)
        source_end=start+(end-cursor)
        if not(lo_ext<=start<=first<=last<source_end<=hi):
            raise PlanError("ショット区間の計算が不正です（内部エラー）")
        if energy_at is not None and not callable(energy_at):
            raise PlanError("楽曲エネルギー関数が不正です")
        strength=number(energy_at(b/FPS),"music energy") if energy_at else .5
        strength=max(0., min(1.,strength))
        aligned = bool(
            opts and i == len(groups) - 1 and use_climax
            and _beat_period(beats) is not None
            and abs(b - climax_frame) <= _beat_period(beats))
        shot_id=f"shot-{i+1:03d}"
        shot=Shot(shot_id,start,source_end,cursor,end,
                  anchor.event_id,b,tuple({"id":e.event_id,"role":e.role,
                    "match_time":e.match_time,"source_frame":e.video_frame,
                    "output_frame":cursor+e.video_frame-start,
                    "victim":e.victim,"killer":e.killer} for e in group),
                  _camera(group,sync,start,source_end,preferences.camera_intensity,strength,i,
                          is_finale=is_last_group),
                  round(preferences.grade*(.7+.3*strength),4),
                  climax_aligned=aligned,
                  finale_tail=bool(is_last_group
                                   and (end-b) >= frame(1.2)))
        shots.append(shot);cursor=end;prev_source_end=source_end
        used_source_intervals.append((start,source_end))
        if not opts:
            unaligned_shots.append(shot_id)
            unaligned_event_ids.extend(e.event_id for e in group)
        elif extended:
            extended_shots.append(shot_id)
            aligned_shots.append(shot_id)
            max_extended_pre=max(max_extended_pre,(first-start)/FPS)
        else:
            aligned_shots.append(shot_id)
    if not shots and music_omitted:
        raise PlanError(
            f"楽曲区間{music_seconds:.1f}秒が短すぎて、最初のキル場面が"
            "収まりません。楽曲区間を長くするか、別の楽曲を"
            "選んでください")
    if not shots:
        raise PlanError(
            f"キル{len(selected)}件すべてが録画の端にあり、ショットを"
            f"作れませんでした（ビート{len(beats)}個／"
            f"楽曲区間{music_seconds:.1f}秒）。録画の範囲を確認してください")
    warnings=[]
    if len(beats)<3:
        warnings.append(
            f"楽曲区間{music_seconds:.1f}秒で検出できたビートが{len(beats)}個"
            "だけのため、音ハメなしの通常タイミングで制作します。"
            "別の楽曲や区間だと合わせられる場合があります")
    if extended_shots:
        warnings.append(
            f"音ハメのため{len(extended_shots)}ショットはキル前の映像を"
            f"長めにしました（最長{max_extended_pre:.1f}秒／"
            f"最初のビート{first_beat_seconds:.1f}秒）")
    if unaligned_shots and len(beats)>=3:
        warnings.append(
            f"ビートに合わせられなかったキルが{len(unaligned_event_ids)}件"
            f"あります（ビート{len(beats)}個／"
            f"最初のビート{first_beat_seconds:.1f}秒／"
            f"楽曲区間{music_seconds:.1f}秒）。"
            "そのキルは通常タイミングで制作します")
    if music_omitted:
        omitted.extend(music_omitted)
        warnings.append(
            f"楽曲区間{music_seconds:.1f}秒でBGMが終わります。"
            f"残りのキル{len(music_omitted)}件は楽曲に収まらないため"
            "入りません。楽曲区間を長くすると改善します")
    if cursor>music_frames:  # defensive: the cap above prevents this
        warnings.append(
            f"ショットの合計{cursor/FPS:.1f}秒が楽曲区間{music_seconds:.1f}秒"
            "より長いため、後半はBGMが終わります。"
            "楽曲区間を長くすると改善します")
    finale = shots[-1]
    return {"schema":SCHEMA,"fps":FPS,"status":"PLAN_ONLY", "duration_frames":cursor,
            "beat_frames":beats,"downbeat_frames":downbeats,
            "shots":[asdict(s) for s in shots],
            "omitted_event_ids":omitted,"mode":"recording_preview",
            "capture_qa":"NOT_RUN","reference_analysis":"NOT_RUN",
            "warnings":warnings,
            "beat_alignment":{
                "beat_count":len(beats),
                "downbeat_count":len(downbeats),
                "first_beat_seconds":(round(first_beat_seconds,3)
                                      if first_beat_seconds is not None else None),
                "music_seconds":round(music_seconds,3),
                "kill_count":len(selected),
                "aligned_shots":aligned_shots,
                "extended_pre_shots":extended_shots,
                "unaligned_shots":unaligned_shots,
                "unaligned_event_ids":unaligned_event_ids,
                # fix48: kill-anchor minus nearest measured hit.
                "kill_hit_diff_ms":[
                    {"shot_id":sh.shot_id,
                     "diff_ms":round(
                         (sh.anchor_output
                          - min(raw_beat_frames,
                                key=lambda b:abs(b-sh.anchor_output)))
                         *1000.0/FPS,1)}
                    for sh in shots] if raw_beat_frames else [],
                "wave_order":wave_order},
            # Climax alignment of the finale (design sec. 4). The frame
            # is recorded only when the drop was inside the selected
            # music section; "used" is True only when the final shot's
            # anchor beat actually landed within one beat period of it.
            "climax_frame": climax_frame if use_climax else None,
            "climax_finale": {"used": bool(finale.climax_aligned),
                              "finale_beat": finale.anchor_output if finale.climax_aligned else None}}


def _shot_has_kill(shot):
    events = shot.get("events") if isinstance(shot, dict) else None
    return isinstance(events, (list, tuple)) and any(
        isinstance(e, dict) and e.get("role") == "kill" for e in events)


def all_kill_scenes_dropped(shots, keep_count):
    """True when truncating to ``keep_count`` shots removes every
    target kill scene while assist/death scenes remain.

    2026-12-11 PC: the first three shots were assist scenes and
    every kill scene sat in the truncated tail, so the exported
    montage contained no kill scene at all -- that must be shouted
    in the log, not buried in the truncation record.
    """
    if not isinstance(shots, list) or type(keep_count) is not int:
        return False
    kept, dropped = shots[:keep_count], shots[keep_count:]
    return (any(_shot_has_kill(s) for s in dropped)
            and not any(_shot_has_kill(s) for s in kept))


ALL_KILL_SCENES_DROPPED_WARNING = (
    "⚠ 注意：切り捨てにより、対象自身のキル場面が全部なくなります"
    "（残るのはアシスト／デス場面のみです）。"
    "キル場面を入れる場合は「場面の選び方」をキルだけにして"
    "再制作するか、切り捨ての原因を直してから再制作してください")


def truncate_plan(plan, keep_count, event):
    """End the montage after ``keep_count`` shots and record why.

    Aimin's rule (2026-12-11): when a filmed clip runs out or a shot
    cannot be filmed, finish and export up to the completed shots
    instead of stopping the whole production; the music likewise
    only has to cover the video, and when the music ends first the
    video ends there.  This helper is the single place that cuts
    the plan tail: shots, duration, and every per-shot record that
    must stay in step with the shot list (capture handoff/selection,
    auto judgment) are trimmed together, and the dropped shots with
    their reason are recorded in ``plan["truncation"]`` so the
    manifest explains the shorter video.  Identity/approval checks
    are NOT truncation reasons and never reach this helper.
    Returns the dropped shot ids ([] when nothing was dropped).
    """
    if not isinstance(event, dict):
        raise PlanError("切り捨ての理由が不正です")
    shots = plan.get("shots") if isinstance(plan, dict) else None
    if not isinstance(shots, list) or not shots:
        raise PlanError("切り捨てる計画にショットがありません")
    if type(keep_count) is not int or not 1 <= keep_count <= len(shots):
        raise PlanError("切り捨て後に残るショット数が不正です")
    if keep_count == len(shots):
        return []
    kept, dropped = shots[:keep_count], shots[keep_count:]
    kept_ids = [s["shot_id"] for s in kept]
    record = dict(event)
    record.update({
        "all_kill_scenes_dropped":
            all_kill_scenes_dropped(shots, keep_count),
        "kept_shots": keep_count,
        "original_shots": len(shots),
        "dropped_shot_ids": [s["shot_id"] for s in dropped],
        "original_duration_frames": plan.get("duration_frames"),
        "new_duration_frames": kept[-1]["output_end"],
    })
    plan["shots"] = kept
    plan["duration_frames"] = kept[-1]["output_end"]
    if isinstance(plan.get("downbeat_frames"), list):
        plan["downbeat_frames"] = [
            b for b in plan["downbeat_frames"]
            if isinstance(b, int) and b < plan["duration_frames"]]
    if isinstance(plan.get("beat_frames"), list):
        plan["beat_frames"] = [b for b in plan["beat_frames"]
                               if isinstance(b, int)
                               and b < plan["duration_frames"]]
    # fix49: beat_alignment must shrink with the shot list
    # (1714 diagnostics listed shot-004 / kill_count=4 for a
    # 3-shot output after truncation).
    alignment = plan.get("beat_alignment")
    if isinstance(alignment, dict):
        for key in ("aligned_shots", "extended_pre_shots",
                    "unaligned_shots"):
            if isinstance(alignment.get(key), list):
                alignment[key] = [sid for sid in alignment[key]
                                  if sid in kept_ids]
        if isinstance(alignment.get("kill_hit_diff_ms"), list):
            alignment["kill_hit_diff_ms"] = [
                row for row in alignment["kill_hit_diff_ms"]
                if not isinstance(row, dict)
                or row.get("shot_id") in kept_ids]
        kept_kills = sum(
            1 for s in kept for e in (s.get("events") or [])
            if isinstance(e, dict) and e.get("role") == "kill")
        if alignment.get("kill_count") != kept_kills:
            alignment["truncated_from_kill_count"] = alignment.get(
                "kill_count")
        alignment["kill_count"] = kept_kills
    for key in ("capture_handoff", "capture_selection", "auto_judgment"):
        section = plan.get(key)
        if isinstance(section, dict) and isinstance(section.get("shots"), list):
            section["shots"] = [row for row in section["shots"]
                                if not isinstance(row, dict)
                                or row.get("shot_id") in kept_ids]
    if isinstance(plan.get("climax_frame"), int) \
            and plan["climax_frame"] >= plan["duration_frames"]:
        plan["climax_frame"] = None
        plan["climax_finale"] = {"used": False, "finale_beat": None}
    truncation = plan.get("truncation")
    if not isinstance(truncation, dict) \
            or truncation.get("schema") != "AC_MONTAGE_TRUNCATION_V1" \
            or not isinstance(truncation.get("events"), list):
        truncation = {"schema": "AC_MONTAGE_TRUNCATION_V1", "events": []}
        plan["truncation"] = truncation
    truncation["events"].append(record)
    warnings = plan.get("warnings")
    if isinstance(warnings, list) and record.get("reason"):
        warnings.append(
            f"{keep_count}ショット目までで終わりにして書き出します"
            f"（{record['reason']}）")
    return record["dropped_shot_ids"]
