"""Presentation vocabulary for おまかせ (auto) production.

Rebuilt 2026-12-12 from the lolnam / janetto analysis
(research/lolnam-janetto-effects-analysis.md): the references do
not stack effects on the kill.  One unified low-saturation warm
grade for the whole montage, a bright haze instead of a dark
vignette, highlight glow, exactly one small punctuation after
the kill, a small name-plate callout, fade/dissolve/fog
transitions only, no beat shake, and one deep selective
slow-motion dip only where it fits the music and the scene
(fix35-D: judged per shot, with the reason recorded in the
plan; the dip minimum may sit before the kill, just after it,
or in the post-kill linger).  Scene
variety comes from camera and speed, never from cycling hues.

This module is pure logic: it turns one judged shot (tier, energy,
BPM, events) into a bounded ``presentation`` dict that travels in
the style, so preview and production render identically and the
segment cache key separates different presentations.  Rendering
lives in production_render (per-shot video/audio) and assemble
(music ducking only; no synthesized kill SFX).  The one exception
is the fix64 impact envelope below: its FFmpeg filter fragments
are pure strings built here, next to the envelope spec they must
stay in sync with, and production_render only inserts them.

All strengths are scaled from PRESENTATION_INTENSITY below -- the
single place to turn the whole vocabulary down if it ever feels
too strong.  The kill moment itself is never covered: speed ramps
keep the kill frame and both shot endpoints fixed, and the
callout is small, bottom-centre (fix56), fade-only.
"""
from __future__ import annotations

import math

from .planner import FPS, PlanError, number

# Single tuning point for the whole presentation vocabulary.
# 1.0 = as designed; 0 disables that family.
PRESENTATION_INTENSITY = {
    "speed": 1.0,        # slow into kill / accelerate out
    "music_duck": 1.0,   # music stop/duck on kills
    # No "sfx" intensity: Aimin 2026-12-12 rejected synthesized
    # kill sounds ("pon" etc.) -- never add them back.
    "grade": 1.0,        # unified colour grade (same every scene)
    "callout": 0.0,      # fix59 B: kill text abolished (Aimin
                         # 2026-12-14) -- never auto-created
    "beat_motion": 1.0,  # section-boundary zoom punch (no shake)
    "glow": 1.0,         # highlight glow + bright haze
    "structure": 1.0,    # energy-curve intensity scaling
}

TIER_FACTOR = {"quiet": 0.35, "medium": 0.7, "hot": 1.0}

# Kill slow-motion (fix35, research/kill-presentation-patterns.md):
# deep and selective, not shallow on every kill.  Quiet shots get
# no slow at all; the finale / multi-kill final kill is deepest.
# The dip starts 1.2s before the kill, is slowest 0.2s after it
# (the kill instant itself stays at a readable 0.6-0.75x), and
# the exit completes 1.5s after the kill.  Shot length, the kill
# frame and both endpoints are fixed, so the source frames the
# dip saves are repaid as a low compensation plateau spread over
# the rest of each side of the shot, never as a burst.
# fix38: finale floor 0.30 -> 0.40 and hot 0.40 -> 0.45
# (19:00 analysis: duplicate-frame judder in the deep slow
# sections; the selective-slow judgment itself is unchanged).
SLOW_MIN_SPEED = {"quiet": 0.75, "medium": 0.55, "hot": 0.45, "finale": 0.40}  # fix75 every kill, depth by tier/energy
SLOW_ENTRY_SECONDS = 1.2
SLOW_MIN_OFFSET_SECONDS = 0.2
SLOW_EXIT_SECONDS = 1.5
# Music ducking (fix35): the references never stop the music for
# an ordinary kill.  Normal kills duck shallowly or not at all;
# a stop is reserved for the finale / drop-aligned final kill,
# and even that is capped well below the old 0.92 cut.
MUSIC_DUCK_MAX_DEPTH = 0.35
MUSIC_DUCK_DEPTH = {"quiet": 0.0, "medium": 0.12, "hot": 0.20}
MUSIC_DUCK_HIGHLIGHT_DEPTH = 0.25  # multi-kill final, no stop

# Slow-motion judgment (fix35-D, Aimin 2026-12-12 15:40/15:41):
# slow is NOT put on every kill.  Per shot it is scored from BPM,
# beat placement (kill on a beat / downbeat / drop or between
# beats) and the scene (tier, multi-kill, finale, energy, motion,
# margin around the kill); below SLOW_MIN_SCORE -- or on a veto
# (quiet, no kill, no placement with enough margin) -- the shot
# stays at normal speed and every other presentation family is
# kept.  When slow fits, its minimum (anchor) is also placed by
# judgment, not fixed at kill+0.2s: before the kill for a busy
# approach / skill moment, just after it for the impact, or in
# the post-kill linger.  The kill instant stays readable, and
# shot length / endpoints / kill frame stay fixed either way.
# The decision, placement and reason travel in the plan as
# presentation["slow_judgment"] (Japanese reason + codes).
SLOW_MIN_SCORE = 2
SLOW_PLACEMENTS = {"pre_kill": -0.6, "kill": SLOW_MIN_OFFSET_SECONDS,
                   "post_linger": 0.8}
SLOW_PLACEMENT_LABELS = {
    "pre_kill": "キル前（接近・スキル発動）",
    "kill": "キル直後",
    "post_linger": "キル後余韻",
}
# Margin (pre, post seconds around the kill) each placement
# needs: its entry and exit must have room to develop without
# a compensation burst (pre/linger dips are narrower and a
# little shallower than the kill dip for exactly that reason:
# the frames a dip saves are repaid on its own side of the
# fixed kill frame).  The normal post-kill tail is ~1.0s, so
# "kill" accepts that; "post_linger" needs a genuinely long
# tail, "pre_kill" a long lead-in but then tolerates the
# short tail.
SLOW_PLACEMENT_MARGINS = {"pre_kill": (2.6, 0.8),
                          "kill": (SLOW_ENTRY_SECONDS, 1.0),
                          "post_linger": (0.8, 3.4)}
SLOW_OFF_KILL_MIN_SPEED = 0.50  # pre/linger depth floor
SLOW_REASON_LABELS = {
    "quiet_tier": "静かな場面のためスローなし",
    "no_kill": "キルがない場面のためスローなし",
    "insufficient_margin": "キル前後の余白不足",
    "profile_unavailable": "速度プロファイルを作れない短さ",
    "intensity_off": "スロー演出が無効設定",
    "rationing": "緩急配給制（動画合計3か所まで）",
    "tier_hot": "強い場面",
    "tier_medium": "中程度の場面",
    "finale": "フィナーレ",
    "drop_aligned": "ドロップ一致",
    "multi_kill": "マルチキル",
    "energy_high": "音楽エネルギーが高い",
    "energy_low": "音楽エネルギーが低い",
    "bpm_fits_slow": "遅めのBPMでスローが合う",
    "bpm_fast": "速いBPMで深いスローが音ハメを壊しやすい",
    "bpm_very_fast": "非常に速いBPMで深いスローが音ハメを壊す",
    "bpm_unknown": "BPM不明",
    "beat_aligned": "キルがビートに一致",
    "downbeat_aligned": "キルがダウンビートに一致",
    "beat_misaligned": "キルがビートの間で音ハメ不一致",
    "beat_offset_moderate": "キルとビートのずれが中程度",
    "beat_unknown": "ビート配置不明",
    "motion_rich": "映像の動きが多くスローを活かせる",
    "motion_sparse": "映像の動きが少なくスローの効果が薄い",
    "placement_kill_highlight": "見せ場のためキル直後に最低点",
    "placement_pre_approach": "動きの多い接近・スキル発動をキル前で見せる",
    "placement_post_linger": "長い余韻に最低点を置く",
    "placement_anchor_on_beat": "最低点がビートに一致",
    "placement_anchor_on_downbeat": "最低点がダウンビートに一致",
    "score_below_threshold": "合う要素が足りない",
    "accent_budget": "演出を絞るため他のアクセントを優先",
}

# Transitions: fade / dissolve only (fix38, 19:00 clip
# analysis: a near-white frame at ~14s from fadewhite and a
# near-black frame at ~9s from the stacked edge dips; neither
# exists in the references).  fadeblack/fadewhite and the
# geometric xfade shapes never appear; old plans carrying
# them render as a plain fade (validate_presentation).
# fix61: xfade "fade" goes through black; dissolve only.
TRANSITION_CYCLE = ("dissolve",)
# Scene-transition widths by tier (fix36-B, Aimin: scenes
# should connect smoothly).  Lengthened from 0.30/0.24/0.18s;
# assemble floors/caps them to [0.40, 0.65]s and never lets a
# blend reach the next kill (production_render._plan_transitions).
# fix42 (Aimin: smooth scene/camera switches): lengthened again.
# fix44 (clips-1142-1231 analysis): long dissolves double-expose
# two very different compositions and read as mosaic/noise;
# references are cut-centred.  Short fade only.
TRANSITION_SECONDS = {"hot": 0.25, "medium": 0.20, "quiet": 0.15}

# One unified grade for the whole montage (measured references:
# HSV saturation median 0.23-0.34 vs our old 0.48, R/B 1.10-1.22
# warm, corners brighter than centre from haze).  Saturation is
# pulled DOWN to 0.85, hue never rotates, blacks are lifted and
# highlights rolled off in production_render's base chain.
# fix38: the 19:00 clips measured R/B 0.82 (still cold) with
# the old balance; the midtone balance below is ~1.3x warmer
# in R/B on synthetic frames, landing near the reference
# 1.10-1.22.  production_render's colorbalance mirrors it.
# fix56 (0153 harsh reviews + perfect-10 proposals, measured on
# synthetic frames): the fix54 grade landed R/B 0.72-0.94 (blue-
# grey) on the snow map with corners at half the centre
# brightness.  Warm the midtone balance back so a neutral frame
# lands R/B ~1.15 and a blue-snow frame ~0.92 (the source itself
# is blue; pushing it to 1.05+ would orange-overshoot neutrals,
# the fix50 failure), drop global saturation to 0.84 while the
# render chain desaturates green/yellow background hues by
# roughly a third and lifts red/magenta subject hues, lift the
# shadow floor (curves 0/0.045, no crushed blacks) and steepen
# the S-curve a little for subject/background separation.
# production_render's eq/curves/colorbalance/huesaturation chain
# mirrors these values.
UNIFIED_GRADE = {"name": "unified", "hue": 0.0, "saturation": 0.84,
                 "contrast": 1.06, "balance": (0.10, -0.015, -0.12)}
# fix54: other-AI reviews called the colour flat/grey (Claude:
# saturation index low, midtones heavy and flat; Genspark:
# saturation fell to olive-grey).  Warm balance stays at the
# fix53 neutral-leaning value (orange overshoot is the known
# failure), saturation/contrast rise a little and the render
# curves become a mild S (see production_render).  Measured
# on synthetic frames in the fix54 test: R/B stays ~1.06-1.12.
# fix53: 2113 still "色味がまじで酷い" at the fix50 values.
# Halve the warm balance toward neutral, restore a little
# saturation/contrast so skill colours are not washed out,
# and cut haze/glow (brown fog).  Target R/B ~1.06-1.12.
# fix50: 1816 overshot orange (R/B 1.31, saturation 0.375,
# luminance down) after fix49 strengthened the balance from
# the 1714 value (R/B 1.05).  Back toward 1714, slightly
# warmer than it, saturation down: target R/B 1.12-1.16,
# saturation ~0.30 (reference 1.10-1.22 / 0.23-0.34).
# Kept as a one-entry tuple for callers that iterate palettes.
GRADE_PALETTES = (UNIFIED_GRADE,)


def _clamp(value, lo, hi):
    return max(lo, min(hi, float(value)))


# ------------------------------------------------------------------
# fix64 impact envelope (Aimin: effects too plain; make the skill /
# kill moment flashy).  ONE smooth hill drives every family at
# once -- saturation, contrast, brightness/glow, zoom punch and
# vignette -- only around the moment (+-0.24..0.34s by tier),
# never as a constant grade.
#
# Shape: raised cosine (Hann) per moment,
#   env(t) = weight * (0.5 + 0.5*cos(PI*clip((t-centre)/half,-1,1)))
# which is exactly 0 at both edges, 1 at the centre, and has zero
# derivative at the edges AND the peak, so there is no hard ON/OFF
# step anywhere (the old glow pulse stepped 0 -> kill_boost in one
# frame at kill+0.10s; the old zoom Gaussian sigma 0.075s was
# already smooth but died by +-0.2s).  Moments combine with max(),
# never a sum, so overlapping kill/AA hills cannot stack past the
# designed peak.  Max per-frame envelope change at 60fps is
# PI/(2*half*60) ~= 0.08, i.e. saturation moves <=0.03/frame.
#
# The constant unified grade above is KEPT, not weakened: it is
# the measured reference match (saturation 0.84 vs the old 0.48
# index; fix50 orange overshoot when pushed, fix54 flat/grey when
# pulled).  Flashiness comes from the peak-to-baseline contrast
# of a short relative boost on top of it: at a hot kill the
# effective saturation reaches 0.84*1.34 ~= 1.13 and contrast
# ~1.09*1.085 ~= 1.18 for a few frames, then both return to the
# measured baseline.  Raising the constant grade instead would
# re-create the fix50 wash on every frame; weakening it would
# re-create the fix54 grey between kills.
#
# Vignette angles are measured on white with FFmpeg 8.1 (corner /
# centre: 0.14 -> ~0.96, 0.20 -> ~0.92, 0.26 -> ~0.87,
# 0.30 -> 0.83, centre always 1.0), so the peak-only vignette
# focuses the frame without crushing corners the way the old
# constant vignette did; off-peak the angle is exactly 0.
# Zoom peaks are the 1.03-1.06x punch (quiet..highlight).
IMPACT_BOOSTS = {
    # tier: saturation/contrast/brightness are relative adds on
    # top of the base chain (eq multipliers 1+boost*env, except
    # brightness which is additive); zoom is the scale add;
    # vignette_angle is the peak FFmpeg vignette angle.
    # fix76 (Aimin/DeepSeek): flashier skill/skin colour --
    # stronger saturation/contrast/zoom-punch/vignette peak.
    # fix87 (Aimin/DeepSeek): flashier peak, same smooth hill.
    # DeepSeek's step flash (brightness 0.45 between()) and
    # sustained CA are NOT adopted -- they flicker; the peak
    # rises inside the raised-cosine envelope instead.
    "quiet": {"saturation_boost": 0.26, "contrast_boost": 0.060,
              "brightness_boost": 0.034, "zoom": 0.065,
              "vignette_angle": 0.18, "half_width_seconds": 0.26},
    "medium": {"saturation_boost": 0.40, "contrast_boost": 0.100,
               "brightness_boost": 0.048, "zoom": 0.085,
               "vignette_angle": 0.26, "half_width_seconds": 0.32},
    "hot": {"saturation_boost": 0.50, "contrast_boost": 0.130,
            "brightness_boost": 0.064, "zoom": 0.100,
            "vignette_angle": 0.33, "half_width_seconds": 0.36},
    "highlight": {"saturation_boost": 0.56, "contrast_boost": 0.155,
                  "brightness_boost": 0.080, "zoom": 0.110,
                  "vignette_angle": 0.38, "half_width_seconds": 0.40},
}
# AA (auto-attack / skill action) moments, when the planner
# supplies their intervals, ride the same envelope at reduced
# weight: an AA hit is punctuation, the kill is the peak.
# Own knob, not a PRESENTATION_INTENSITY key: that dict's key set
# is a recorded contract (vocabulary test), and the impact hill
# already scales by tier.  0 disables the family.
IMPACT_INTENSITY = 1.0
IMPACT_AA_WEIGHT = 0.75
IMPACT_AA_MAX_INTERVALS = 32
# fix66 (2357 reviews + Aimin: skill effects may be emphasised
# more).  The plan-recorded boosts above stay unchanged (old
# plans / cache contract); the renderer-facing fragments apply
# these multipliers inside the same raised-cosine envelope, so
# nothing is constant and there is still no hard ON/OFF:
# * selective glow x2 -- the glow branch is thresholded
#   highlights only (production_render curves 0/0 0.6/0 1/1,
#   blurred, screen-blended), so doubling its brightness pulse
#   doubles the highlight/skill contribution, not the whole
#   frame.  Peak capped so an old plan at the kill_boost
#   validation ceiling cannot white-out.
# * saturation boost x1.30 -- peak relative saturation becomes
#   quiet +21% / medium +34% / hot +44% / highlight +50%
#   (capped) for a few frames, then returns to the measured
#   unified grade.  AA hills peak at IMPACT_AA_WEIGHT of that.
# * background desaturation -- see the "background" fragment in
#   impact_filter_fragments.  No FFmpeg selective-saturation
#   filter takes a per-frame expression (huesaturation /
#   selectivecolor / vibrance are float + timeline-enable only),
#   and a spatial maskedmerge desat measured ~25x slower than
#   the eq fragment at 1080p (39.7s vs 1.6s for 2s synthetic),
#   so the background fragment is a 4-step huesaturation
#   staircase on the green/yellow terrain hues (the hues the
#   base grade already desaturates), each step gated to the
#   window where the envelope exceeds its threshold.  Measured
#   on a synthetic green frame: peak saturation index
#   0.658 -> 0.598, largest single-frame step 0.016 (below the
#   eq hill's own <=0.03/frame), red subject hues untouched.
#   It is returned as its own fragment, NOT spliced into "eq":
#   huesaturation is absent from older FFmpeg builds and
#   production_render already guards its base-chain use with
#   _ffmpeg_has_filter -- the integrator must splice
#   fragments["background"] under that same guard.
# * directional motion blur: NOT implemented, deliberately.
#   dblur's angle/radius are floats with timeline-enable only
#   (a hard ON/OFF at the kill, against the envelope rule),
#   the true skill/camera direction is not in the presentation
#   data (a fixed angle is wrong whenever the action runs the
#   other way), it blurs the subject that must stay readable
#   at the kill, and the temporal substitutes (tmix/tblend)
#   ghost -- the mosaic/duplicate complaint in the same
#   reviews.  The zoom punch + hit-stop blend interpolation
#   already give the moment its motion feel without smearing.
IMPACT_GLOW_MULTIPLIER = 2.0
IMPACT_GLOW_PEAK_CAP = 0.38  # fix87 bloom peak
IMPACT_SATURATION_MULTIPLIER = 1.30
IMPACT_SATURATION_PEAK_CAP = 0.60  # fix87 colour peak
IMPACT_BACKGROUND_DESAT_STEP = -0.15
IMPACT_BACKGROUND_DESAT_THRESHOLDS = (0.2, 0.4, 0.6, 0.8)
_IMPACT_KEYS = {"saturation_boost", "contrast_boost",
                "brightness_boost", "zoom", "vignette_angle",
                "half_width_seconds", "aa_moments"}


def normalize_aa_intervals(aa_intervals, duration_seconds=None):
    """AA intervals -> [[centre, half_width], ...] plan moments.

    Contract (planner -> presentation): ``aa_intervals`` is None
    (the default; no AA data, behaviour unchanged) or an iterable
    of shot-local OUTPUT-timeline intervals in seconds, each
    either a ``(start, end)`` pair or a dict with ``start``/``end``
    (``start_seconds``/``end_seconds`` and ``start_time``/
    ``end_time`` are also accepted).  The hill centres on the
    interval midpoint and widens with the interval
    (half = clamp(span/2 + 0.16, 0.24, 0.45)) so the whole action
    sits inside the boost.  Intervals whose hill cannot reach the
    shot are dropped when ``duration_seconds`` is known; malformed
    input is PlanError, never silently guessed (module policy).
    """
    if aa_intervals is None:
        return []
    try:
        items = list(aa_intervals)
    except TypeError:
        raise PlanError("AA区間の形式が不正です")
    if len(items) > IMPACT_AA_MAX_INTERVALS:
        raise PlanError("AA区間が多すぎます")
    moments = []
    for item in items:
        if isinstance(item, dict):
            pair = None
            for start_key, end_key in (("start", "end"),
                                       ("start_seconds",
                                        "end_seconds"),
                                       ("start_time", "end_time")):
                if start_key in item and end_key in item:
                    pair = (item[start_key], item[end_key])
                    break
            if pair is None:
                raise PlanError("AA区間の形式が不正です")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            pair = (item[0], item[1])
        else:
            raise PlanError("AA区間の形式が不正です")
        start = number(pair[0], "AA区間 start")
        end = number(pair[1], "AA区間 end")
        if end < start:
            raise PlanError("AA区間の終了が開始より前です")
        centre = (start + end) / 2.0
        half = _clamp((end - start) / 2.0 + 0.16, 0.24, 0.45)
        if duration_seconds is not None and (
                centre + half < 0.0
                or centre - half > float(duration_seconds)):
            continue  # hill never reaches this shot
        moments.append([round(centre, 4), round(half, 4)])
    moments.sort()
    return moments


def build_impact(tier, highlight=False, aa_intervals=None,
                 duration_seconds=None, intensity=None):
    """Impact dict for one shot, or None when intensity is off.

    Tier already encodes scene/music energy (auto_judgment), so
    the table is not re-scaled by energy; ``intensity`` defaults
    to IMPACT_INTENSITY and scales the boosts (zoom stays inside
    the 1.03-1.06x punch).  AA moments are recorded in the plan
    so the renderer needs no planner data.
    """
    if intensity is None:
        intensity = IMPACT_INTENSITY
    intensity = _clamp(intensity, 0.0, 1.5)
    if intensity <= 0.01:
        return None
    table = IMPACT_BOOSTS["highlight" if highlight
                          else tier if tier in IMPACT_BOOSTS
                          else "medium"]
    impact = {
        "saturation_boost": round(
            _clamp(table["saturation_boost"] * intensity, 0.0, 0.6), 4),
        "contrast_boost": round(
            _clamp(table["contrast_boost"] * intensity, 0.0, 0.17), 4),
        "brightness_boost": round(
            _clamp(table["brightness_boost"] * intensity, 0.0, 0.10), 4),
        "zoom": round(_clamp(table["zoom"] * intensity, 0.0, 0.11), 4),
        "vignette_angle": round(
            _clamp(table["vignette_angle"] * intensity, 0.0, 0.35), 4),
        "half_width_seconds": table["half_width_seconds"],
        "aa_moments": normalize_aa_intervals(aa_intervals,
                                             duration_seconds),
    }
    return impact


def _validate_impact(value):
    """Bounded validation for the recorded impact dict."""
    if not isinstance(value, dict) or set(value) != _IMPACT_KEYS:
        raise PlanError("インパクト演出の形式が不正です")
    out = {}
    for key, hi in (("saturation_boost", 0.6),
                    ("contrast_boost", 0.17),
                    ("brightness_boost", 0.10),
                    ("zoom", 0.11),
                    ("vignette_angle", 0.35)):
        checked = number(value[key], f"インパクト {key}")
        if not 0 <= checked <= hi:
            raise PlanError(f"インパクト {key} が範囲外です")
        out[key] = checked
    half = number(value["half_width_seconds"],
                  "インパクト half_width_seconds")
    if not 0.2 <= half <= 0.4:
        raise PlanError("インパクト half_width_seconds が範囲外です")
    out["half_width_seconds"] = half
    moments = value["aa_moments"]
    if not isinstance(moments, list) \
            or len(moments) > IMPACT_AA_MAX_INTERVALS:
        raise PlanError("インパクト aa_moments が不正です")
    checked_moments = []
    for moment in moments:
        if not isinstance(moment, list) or len(moment) != 2:
            raise PlanError("インパクト aa_moments が不正です")
        centre = number(moment[0], "インパクト aa centre")
        width = number(moment[1], "インパクト aa half_width")
        if not -1.0 <= centre <= 60.0 or not 0.2 <= width <= 0.45:
            raise PlanError("インパクト aa_moments が範囲外です")
        checked_moments.append([centre, width])
    out["aa_moments"] = checked_moments
    return out


def impact_moments(impact, event_times=(), aa_intervals=None):
    """[(centre, half_width, weight), ...] for the envelope.

    ``event_times`` are shot-local seconds of the kill/assist
    events (the renderer already derives these from the shot);
    each is a full-weight hill of the impact half-width.  AA
    hills come from ``aa_intervals`` when given (same contract
    as normalize_aa_intervals), else from the plan-recorded
    ``impact["aa_moments"]``; either way they weigh
    IMPACT_AA_WEIGHT.  Near-duplicate centres (<1 frame apart,
    same width/weight) collapse to one hill.
    """
    if not impact:
        return []
    impact = _validate_impact(impact)
    half = impact["half_width_seconds"]
    moments = []
    for t in event_times or ():
        centre = number(t, "インパクト event time")
        moments.append((round(centre, 4), half, 1.0))
    if aa_intervals is not None:
        aa = normalize_aa_intervals(aa_intervals)
    else:
        aa = impact["aa_moments"]
    for centre, width in aa:
        moments.append((centre, width, IMPACT_AA_WEIGHT))
    moments.sort()
    deduped = []
    for moment in moments:
        if deduped and abs(moment[0] - deduped[-1][0]) < 1.0 / FPS \
                and moment[1:] == deduped[-1][1:]:
            continue
        deduped.append(moment)
    return deduped


def impact_envelope_value(moments, t):
    """Python mirror of the FFmpeg envelope expression (QA/tests)."""
    value = 0.0
    for centre, half, weight in moments:
        u = _clamp((float(t) - centre) / half, -1.0, 1.0)
        value = max(value,
                    weight * (0.5 + 0.5 * math.cos(math.pi * u)))
    return value


def impact_envelope_expression(moments):
    """FFmpeg expression for the envelope, or "0" with no moments.

    Uses only t/clip/cos/max, all available in eq/scale/vignette
    per-frame expressions.  The clip() makes each hill exactly 0
    outside its window while keeping the derivative zero at the
    window edges, so no enable gate is needed for smoothness
    (fragments still gate eq/vignette to skip work off-window;
    at the gate edge every value is the identity, so toggling
    the gate there is not a visual step).
    """
    if not moments:
        return "0"
    hills = [
        f"{weight:.3f}*(0.5+0.5*cos(PI*clip("
        f"(t-{centre:.4f})/{half:.4f},-1,1)))"
        for centre, half, weight in moments]
    env = hills[0]
    for hill in hills[1:]:
        env = f"max({env},{hill})"  # FFmpeg max() is 2-arg
    return env


def impact_filter_fragments(impact, event_times=(),
                            aa_intervals=None, size=(1920, 1080),
                            glow_boost=None):
    """FFmpeg fragments for the impact envelope, by insertion point.

    Returns {"envelope", "eq", "zoom", "vignette", "glow_pulse",
    "background"} with "" for anything that does not apply (no
    impact / no moments), so the renderer can splice
    unconditionally:

    * ``eq`` -- saturation/contrast/brightness hill; insert right
      after the base grade (before the glow split, so the glow
      source is boosted too).  When present it replaces the
      direction accent's triangular brightness pulse, which would
      otherwise stack on the same moment.  fix66: the saturation
      term carries IMPACT_SATURATION_MULTIPLIER (peak-capped).
    * ``zoom`` -- scale+crop punch; replaces the beat_motion
      Gaussian zoom (never stack two scale/crop punches).
    * ``glow_pulse`` -- expression for the glow branch's eq
      brightness (pass the plan's glow kill_boost as
      ``glow_boost``); replaces the old kill+0.10s step-decay
      pulse with the smooth hill peaking on the moment.
      fix66: IMPACT_GLOW_MULTIPLIER x (peak-capped) -- selective
      because that branch holds thresholded highlights only.
    * ``vignette`` -- peak-only forward vignette; insert after
      the glow/haze (so it is frame-fixed, not zoomed, and nets
      against the constant backward-haze corner lift) and before
      any finale fade.
    * ``background`` -- fix66 green/yellow background desat
      staircase (see IMPACT_BACKGROUND_DESAT_*); insert right
      after ``eq`` ONLY when the FFmpeg build has huesaturation
      (same guard production_render uses for its base chain).
      Never splice it unconditionally.

    ``impact_filter_chain`` joins eq+zoom+vignette for callers
    that want one fragment (tests, manual paths); it excludes
    ``background`` for the availability reason above.
    """
    fragments = {"envelope": "0", "eq": "", "zoom": "",
                 "vignette": "", "glow_pulse": "",
                 "background": "", "chroma": ""}
    moments = impact_moments(impact, event_times, aa_intervals)
    if not moments:
        return fragments
    impact = _validate_impact(impact)
    env = impact_envelope_expression(moments)
    fragments["envelope"] = env
    gate = "+".join(
        f"between(t,{max(0.0, centre - half):.4f},"
        f"{centre + half:.4f})"
        for centre, half, _weight in moments)
    sat = impact["saturation_boost"]
    con = impact["contrast_boost"]
    bri = impact["brightness_boost"]
    if sat > 0.001 or con > 0.001 or bri > 0.0005:
        # fix66: saturation boost x1.30 inside the envelope,
        # peak-capped (the multiplier shrinks instead of the
        # plan value changing, so old plans render stronger
        # too and the recorded boost stays the contract).
        # fix86: skill/AA moments are the colour peak (janetto):
        # raise the saturation peak cap a step only when AA/skill
        # moments exist, inside the same smooth envelope -- no
        # step flash, no wider gate.
        peak_cap = IMPACT_SATURATION_PEAK_CAP * (
            1.20 if impact["aa_moments"] else 1.0)
        sat_mult = (min(IMPACT_SATURATION_MULTIPLIER * (
                            1.15 if impact["aa_moments"] else 1.0),
                        peak_cap / sat)
                    if sat > 0.001 else 1.0)
        fragments["eq"] = (
            f"eq=saturation='1+{sat:.4f}*({env})*{sat_mult:.4f}'"
            f":contrast='1+{con:.4f}*({env})'"
            f":brightness='{bri:.4f}*({env})'"
            f":eval=frame:enable='{gate}'")
        # fix66 background desat staircase: one huesaturation
        # step per envelope threshold, gated to the window
        # where that moment's hill exceeds the threshold
        # (weight scales the hill, so an AA moment at 0.75
        # weight only reaches the lower steps).  Windows are
        # derived from the raised cosine, not hand-timed.
        steps = []
        for threshold in IMPACT_BACKGROUND_DESAT_THRESHOLDS:
            windows = []
            for centre, half, weight in moments:
                if weight <= threshold:
                    continue
                width = half * math.acos(
                    _clamp(2.0 * threshold / weight - 1.0,
                           -1.0, 1.0)) / math.pi
                windows.append(
                    f"between(t,{max(0.0, centre - width):.4f},"
                    f"{centre + width:.4f})")
            if windows:
                steps.append(
                    "huesaturation=colors=g+y"
                    f":saturation={IMPACT_BACKGROUND_DESAT_STEP:.4f}"
                    f":enable='{'+'.join(windows)}'")
        fragments["background"] = ",".join(steps)
    zoom = impact["zoom"]
    if zoom > 0.001:
        width, height = int(size[0]), int(size[1])
        # Same scale+crop shape as the beat_motion punch it
        # replaces; amplitude lives in the expression (scale has
        # no timeline enable), identity outside the hills.
        fragments["zoom"] = (
            f"scale=w='{width}*(1+{zoom:.4f}*({env}))'"
            f":h='{height}*(1+{zoom:.4f}*({env}))':eval=frame"
            f",setsar=1,format=yuv420p"
            f",crop={width}:{height}:x='(iw-ow)/2':y='(ih-oh)/2'")
    # fix76: chromatic aberration at the peak only (narrow
    # gate around each moment, small shift scaled to width).
    if zoom > 0.001:
        # fix82 skillshot emphasis: AA/skill moments get one
        # extra px of peak chromatic aberration (cap unchanged,
        # same narrow gate -- no wider window, no text).
        px = max(2, min(5, round(zoom * 45 * int(size[0]) / 1920)
                        + (1 if impact["aa_moments"] else 0)))
        narrow = "+".join(
            f"between(t,{max(0.0, centre - half * 0.45):.4f},"
            f"{centre + half * 0.45:.4f})"
            for centre, half, _w in moments)
        fragments["chroma"] = (
            f"rgbashift=rh={px}:bh=-{px}:enable='{narrow}'")
    angle = impact["vignette_angle"]
    if angle > 0.001:
        fragments["vignette"] = (
            f"vignette=angle='{angle:.4f}*({env})'"
            f":eval=frame:enable='{gate}'")
    if glow_boost is not None:
        boost = _clamp(glow_boost, 0.0, 0.25)
        if boost > 0.001:
            # fix66: selective glow x2 inside the envelope
            # (highlight-threshold branch only), peak-capped.
            glow_mult = min(IMPACT_GLOW_MULTIPLIER,
                            IMPACT_GLOW_PEAK_CAP / boost)
            fragments["glow_pulse"] = (
                f"{boost:.4f}*({env})*{glow_mult:.4f}")
    return fragments


def impact_filter_chain(impact, event_times=(), aa_intervals=None,
                        size=(1920, 1080)):
    """eq+zoom+vignette as one fragment ("" when nothing applies).

    Standalone convenience; production should prefer
    impact_filter_fragments so the vignette can sit after the
    glow/haze and the glow pulse can share the envelope.
    """
    fragments = impact_filter_fragments(impact, event_times,
                                        aa_intervals, size)
    return ",".join(fragments[key]
                    for key in ("eq", "zoom", "vignette")
                    if fragments[key])


# fix56 landing profile (perfect-10 proposals, central judgment):
# on the kill placement the dip is shaped as a landing, not a
# symmetric bowl -- 0.45x already at kill-150ms, a hit-stop at
# impact, then a 0.55x afterglow at kill+400ms.  A multi-kill
# whose neighbouring kill is under 2s away shortens the
# afterglow to 180ms so the next kill is not buried in slow.
# fix66 (Qwen 2357: hit-stop 0.1-0.15s): the hit-stop plateau
# is 8 frames = 0.133s at hitstop_speed (max(0.22, target*0.55),
# so ~0.22-0.30x by tier), integrated into this same landing
# ramp -- approach smoothsteps into it and the afterglow
# smoothsteps out, no separate freeze segment is spliced in.
# Judder avoidance: the speed never reaches 0 (no frozen frame
# is replayed; the integer map advances 2-3 source frames over
# the 8 output frames, a 0.25-0.375x segment), the warp's
# minterpolate blend crossfades those source frames instead of
# duplicating them, and no non-landmark breakpoint may split
# the hit-stop segment (a split quantised to a 1/6 slope piece
# in simulation).  Kill frame / endpoints stay fixed and the
# compensation plateau repays the saved frames as before, so
# shot length and beat alignment do not move.
LANDING_APPROACH_SECONDS = 0.15
LANDING_APPROACH_SPEED = 0.45
LANDING_HITSTOP_FRAMES = 8  # fix66: 0.133s (was 3 frames)
LANDING_AFTERGLOW_SECONDS = 0.40
LANDING_AFTERGLOW_SHORT_SECONDS = 0.18
LANDING_AFTERGLOW_SPEED = 0.55


def speed_breakpoints(n_frames, kill_frame, factor, *, min_speed=None,
                      min_offset_seconds=SLOW_MIN_OFFSET_SECONDS,
                      neighbour_kill_gap_seconds=None):
    """Piecewise-linear time map for one shot, or None.

    Deep selective slow (fix35): playback eases down from the
    compensation plateau starting 1.4s before the dip minimum,
    passes the kill instant at a readable speed, reaches
    ``min_speed`` at ``min_offset_seconds`` relative to the kill
    (default +0.2s; fix35-D may place it before the kill or in
    the linger), and the exit completes 1.3s after the minimum
    (default kill+1.5s).  With no explicit
    ``min_speed`` the depth follows ``factor`` (1.0 -> 0.40x,
    the hot value); with one, ``factor`` is only the intensity
    scaling of that depth (the tier chooses the target, energy
    no longer shallows it).  Shot edges dip briefly (start
    ~0.75x, end ~0.65x, finale tail ~0.45x) so scene boundaries
    get a short stillness instead of a hard speed step.

    Returns [[out_frame, src_frame], ...] covering [0, n_frames].
    The kill frame and both endpoints map to themselves, so the
    shot length, the kill position on the beat and A/V sync at
    the kill are unchanged.  Each side of the kill separately
    consumes exactly its own source length: the frames the dip
    saves are repaid by a compensation plateau (the lowest
    constant speed that balances the side, solved by bisection)
    spread over the whole side.  On a short post-kill tail that
    plateau is necessarily higher and the exit rises earlier;
    the depth and the landmark timings do not change.
    """
    if factor <= 0.01 or n_frames < 2 * FPS:
        return None
    k = int(kill_frame)
    if k < int(0.8 * FPS) or n_frames - k < int(0.8 * FPS):
        return None
    if min_speed is None:
        target = _clamp(1.0 - 0.60 * factor, 0.40, 0.95)
    else:
        depth = (1.0 - _clamp(min_speed, 0.20, 0.95)) \
            * _clamp(factor, 0.0, 1.0)
        target = 1.0 - depth
    if target >= 0.97:
        return None
    pre_len = k / FPS
    post_len = (n_frames - k) / FPS
    try:
        min_t = float(min_offset_seconds)
    except (TypeError, ValueError):
        return None
    if not -1.0 <= min_t <= 1.2:
        return None
    if min_t < 0:
        entry_span, exit_span = 1.0, 1.0
    elif min_t > SLOW_MIN_OFFSET_SECONDS:
        entry_span, exit_span = 1.2, 1.0
    else:
        entry_span = SLOW_MIN_OFFSET_SECONDS + SLOW_ENTRY_SECONDS
        exit_span = SLOW_EXIT_SECONDS - SLOW_MIN_OFFSET_SECONDS
    entry_t = min_t - entry_span
    exit_t = min_t + exit_span
    # Kill-instant speed: readable, above the minimum.  A linger
    # minimum keeps the kill itself faster still; a pre-kill
    # minimum has already recovered part-way by the kill.
    kill_speed = target + (0.65 if min_t > SLOW_MIN_OFFSET_SECONDS
                           else 0.45) * (1.0 - target)
    start_speed = max(0.75, target + 0.20)
    long_tail = post_len >= 3.0
    # A short post-kill tail cannot afford a deep edge dip on
    # top of the slow exit (the compensation plateau would
    # burst); its unfinished exit already leaves the boundary
    # slow, so the dip there is mild.
    if long_tail:
        end_speed, end_dip = target + 0.15, 0.50
    elif post_len >= 1.4:
        end_speed, end_dip = 0.65, 0.35
    else:
        end_speed, end_dip = 0.75, 0.30
    bottom_hold = 0.15 if post_len - min_t >= 1.2 else 0.10
    # Exit shape: a long tail can afford the full gentle rise;
    # a short tail must recover earlier or the compensation
    # plateau turns into a visible burst.  A pre-kill minimum
    # exits across the kill, so it always rises gently (the
    # kill instant must not snap back to full speed).
    exit_power = 0.75 if min_t < 0 or long_tail else \
        0.45 if post_len - min_t >= 1.2 else 0.30

    def smooth(x):
        x = _clamp(x, 0.0, 1.0)
        return x * x * (3.0 - 2.0 * x)

    # fix56 landing shape, kill placement only; pre-kill and
    # linger placements keep the judged bowl above unchanged.
    landing = abs(min_t - SLOW_MIN_OFFSET_SECONDS) < 1e-9
    try:
        gap = float(neighbour_kill_gap_seconds) \
            if neighbour_kill_gap_seconds is not None else None
    except (TypeError, ValueError):
        gap = None
    afterglow_t = (LANDING_AFTERGLOW_SHORT_SECONDS
                   if gap is not None and gap < 2.0
                   else LANDING_AFTERGLOW_SECONDS)
    approach_speed = max(LANDING_APPROACH_SPEED, target)
    hitstop_speed = max(0.22, target * 0.55)
    afterglow_speed = min(0.75, max(LANDING_AFTERGLOW_SPEED,
                                    target + 0.10))
    # fix66: with the 0.133s hit-stop, the short-afterglow
    # midpoint (0.6*0.18 = 0.108s) would fall INSIDE the
    # hit-stop plateau and the control points would be out of
    # order; keep the target point after the plateau and
    # before the afterglow point.
    landing_mid_t = min(
        max(min_t if afterglow_t > min_t else afterglow_t * 0.6,
            LANDING_HITSTOP_FRAMES / FPS + 0.02),
        afterglow_t - 0.02)
    landing_controls = (
        (-0.60, 0.90), (-0.30, 0.62),
        (-LANDING_APPROACH_SECONDS, approach_speed),
        (-0.05, approach_speed * 0.85),
        (0.0, hitstop_speed),
        (LANDING_HITSTOP_FRAMES / FPS, hitstop_speed),
        (landing_mid_t, target),
        (afterglow_t, afterglow_speed),
        (0.80, max(0.72, afterglow_speed + 0.20)),
    )

    def landing_speed(t):
        points = landing_controls
        if t <= points[0][0]:
            return points[0][1]
        for (t0, v0), (t1, v1) in zip(points, points[1:]):
            if t <= t1:
                if t1 <= t0:
                    return v1
                return v0 + (v1 - v0) * smooth((t - t0) / (t1 - t0))
        return points[-1][1]

    def speed(t, plateau_pre, plateau_post):
        # t: seconds relative to the kill frame.
        plateau = plateau_pre if t < 0 else plateau_post
        if t < entry_t:
            value = plateau_pre
        elif t < min_t:
            if min_t <= 0:
                # Minimum before the kill: ease straight to it.
                u = (t - entry_t) / (min_t - entry_t)
                value = plateau_pre - (plateau_pre - target) \
                    * smooth(u ** 1.25)
            elif t < 0:
                u = (t - entry_t) / (0.0 - entry_t)
                value = plateau_pre - (plateau_pre - kill_speed) \
                    * smooth(u ** 1.25)
            else:
                value = kill_speed + (target - kill_speed) \
                    * smooth(t / min_t)
        elif t < min_t + bottom_hold:
            # Hold the bottom briefly: the rendered piecewise
            # map then actually reaches the target depth instead
            # of only touching it at one instant.
            value = target
        elif t < exit_t:
            u = (t - min_t - bottom_hold) \
                / (exit_t - min_t - bottom_hold)
            value = target + (plateau - target) \
                * smooth(u ** exit_power)
        else:
            value = plateau
        if landing and -0.60 <= t <= 0.80:
            shaped = landing_speed(t)
            if t < 0:
                value = min(value, shaped)
            elif t <= afterglow_t:
                value = shaped
            else:
                value = max(value, shaped)
        if t < 0:
            since_start = t + pre_len
            if since_start < 0.45:
                edge = start_speed + (plateau_pre - start_speed) \
                    * smooth(since_start / 0.45)
                value = min(value, edge)
        else:
            to_end = post_len - t
            if to_end < end_dip:
                edge = end_speed + (plateau_post - end_speed) \
                    * smooth(to_end / end_dip)
                value = min(value, edge)
        return value

    def side_integral(plateau, first, last):
        # Source seconds consumed by output frames [first, last).
        total = 0.0
        for frame in range(first, last):
            t = (frame + 0.5 - k) / FPS
            total += speed(t, plateau, plateau) / FPS
        return total

    def solve_plateau(first, last):
        """Lowest plateau >= 1.0 balancing this side, or None."""
        length = (last - first) / FPS
        if side_integral(1.0, first, last) >= length:
            return 1.0
        if side_integral(2.5, first, last) < length:
            return None  # would need an absurd burst; no ramp
        lo, hi = 1.0, 2.5
        for _ in range(28):
            mid = (lo + hi) / 2.0
            if side_integral(mid, first, last) < length:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2.0

    plateau_pre = solve_plateau(0, k)
    plateau_post = solve_plateau(k, n_frames)
    if plateau_pre is None or plateau_post is None:
        if not landing:
            return None
        # fix56: the landing shape fixes slow speeds around the
        # kill, so a short side (kill near the shot end) cannot
        # balance at any plateau <= 2.5.  Dropping the whole ramp
        # would lose the slow motion entirely; use the maximum
        # plateau for recovery and let the per-side rescale below
        # normalize the consumed length (endpoints stay fixed).
        plateau_pre = 2.5 if plateau_pre is None else plateau_pre
        plateau_post = 2.5 if plateau_post is None else plateau_post

    # Cumulative source frames; rescale each side so it consumes
    # exactly its own length (kill/endpoints fixed by construction).
    cumulative = [0.0] * (n_frames + 1)
    for frame in range(n_frames):
        t = (frame + 0.5 - k) / FPS
        cumulative[frame + 1] = cumulative[frame] \
            + speed(t, plateau_pre, plateau_post)
    for first, last in ((0, k), (k, n_frames)):
        consumed = cumulative[last] - cumulative[first]
        if consumed <= 0:
            return None
        scale = (last - first) / consumed
        base = cumulative[first]
        for frame in range(first, last + 1):
            cumulative[frame] = first + (cumulative[frame] - base) * scale

    # Breakpoints: dense (0.2s) around the kill and the edges,
    # sparse on the plateaus, landmarks always present.
    landmarks = {0, k, n_frames}
    entry = k + int(round(entry_t * FPS))
    minimum = k + int(round(min_t * FPS))
    exit_done = k + int(round(exit_t * FPS))
    for point in (entry, minimum, exit_done):
        if 6 <= point <= n_frames - 6:
            landmarks.add(point)
    if landing:
        # fix56 landing landmarks: approach (-150ms), hit-stop
        # end (+8 frames, fix66) and the afterglow point, so
        # the rendered piecewise map actually contains the shape.
        for point in (k - int(round(LANDING_APPROACH_SECONDS * FPS)),
                      k + LANDING_HITSTOP_FRAMES,
                      k + int(round(afterglow_t * FPS))):
            if 6 <= point <= n_frames - 6:
                landmarks.add(point)
    wanted = set(landmarks)
    wanted.update(range(0, n_frames + 1, 48))
    wanted.update(k + offset for offset in range(-84, 102, 12))
    wanted.update(minimum + offset for offset in range(-84, 102, 12))
    wanted.update(range(0, 25, 12))
    wanted.update(range(n_frames - 24, n_frames + 1, 12))
    out_frames = []
    for point in sorted(p for p in wanted if 0 <= p <= n_frames):
        if landing and k < point < k + LANDING_HITSTOP_FRAMES:
            # fix66: never split the hit-stop segment -- a
            # stray grid point inside it quantised to a ~1/6
            # slope piece followed by a jump (judder).  The
            # whole 8 frames render as one segment.
            continue
        if out_frames and point - out_frames[-1] < 6 \
                and point not in landmarks:
            continue
        out_frames.append(point)
    if out_frames[-1] != n_frames:
        out_frames.append(n_frames)
    rounded = []
    for out_f in out_frames:
        item = [out_f, int(round(cumulative[out_f]))]
        if rounded and item[1] <= rounded[-1][1]:
            if landing and out_f == k + LANDING_HITSTOP_FRAMES:
                # Hit-stop quantisation (fix66): the 8 output
                # frames normally advance the source by 2-3
                # frames; if a rescaled short side rounds that
                # to <=0, advance exactly 2 (0.25x segment) --
                # never 0/1, which would replay a source frame
                # for 8 frames and read as a freeze, not a
                # hit-stop.  The following segment absorbs the
                # difference (its source span shrinks by the
                # same amount; endpoints stay fixed).
                item[1] = rounded[-1][1] + 2
            elif out_f in landmarks:
                return None
            else:
                continue
        rounded.append(item)
    if rounded[0] != [0, 0] or rounded[-1] != [n_frames, n_frames] \
            or [k, k] not in rounded or len(rounded) > 64:
        return None
    return rounded


def _nearest_offset_seconds(frames, target_frame):
    """Signed seconds from the nearest frame in ``frames``."""
    cleaned = [int(f) for f in frames or ()
               if isinstance(f, int) and not isinstance(f, bool)]
    if not cleaned:
        return None
    nearest = min(cleaned, key=lambda f: abs(f - target_frame))
    return (target_frame - nearest) / FPS


def _beat_period_seconds(beat_frames, bpm):
    frames = sorted(int(f) for f in beat_frames or ()
                    if isinstance(f, int)
                    and not isinstance(f, bool))
    diffs = [b - a for a, b in zip(frames, frames[1:]) if b > a]
    if diffs:
        return sorted(diffs)[len(diffs) // 2] / FPS
    if bpm:
        return 60.0 / bpm
    return None


def beat_phase_seconds(beat_frames, target_frame, period):
    """fix82: true music-grid phase of a frame, in [0, period).

    Seconds since the preceding beat (extrapolated by whole
    periods when the target sits outside the measured grid).
    The old phase was shot-local anchor % period, which says
    nothing about where the kill sits on the music.  None when
    no usable grid/period -- callers keep the neutral fallback,
    never a guessed phase.
    """
    frames = sorted(int(f) for f in beat_frames or ()
                    if isinstance(f, int)
                    and not isinstance(f, bool))
    if not frames or not period or not 0.25 <= period <= 2.0:
        return None
    offset = (int(target_frame) - frames[0]) / FPS
    return round(offset % period, 4)


def judge_slow_motion(*, tier, energy, motion, bpm, beat_frames=(),
                      downbeat_frames=(), kill_output_frame=None,
                      kill_count=0, pre_seconds=0.0, post_seconds=0.0,
                      is_final=False, climax_aligned=False,
                      multi_kill=False, min_speed=None):
    """Decide whether (and where) slow-motion fits one shot.

    Returns the plan-recorded judgment dict.  ``applied`` is the
    decision; ``placement`` / ``anchor_offset_seconds`` /
    ``anchor_frame`` (shot-local frame of the dip minimum) say
    where it goes when applied.  Scoring and vetoes are the
    SLOW_* constants above; unknown BPM / beats / motion are
    neutral, never guessed.
    """
    codes = []
    score = 0
    highlight = bool(is_final or climax_aligned or multi_kill)
    try:
        bpm_value = float(bpm) if bpm is not None else None
    except (TypeError, ValueError):
        bpm_value = None
    if bpm_value is not None and not 30.0 <= bpm_value <= 300.0:
        bpm_value = None
    period = _beat_period_seconds(beat_frames, bpm_value)
    if bpm_value is None and period:
        derived = 60.0 / period
        # Downbeat-spaced frames derive ~25 BPM, not a tempo;
        # recording it broke validation downstream (fix57).
        bpm_value = derived if 30.0 <= derived <= 300.0 else None
    beat_offset = (_nearest_offset_seconds(beat_frames,
                                           kill_output_frame)
                   if kill_output_frame is not None else None)
    downbeat_offset = (_nearest_offset_seconds(downbeat_frames,
                                               kill_output_frame)
                       if kill_output_frame is not None else None)

    def aligned(offset):
        return offset is not None and (
            abs(offset) <= 0.07
            or (period and abs(offset) <= 0.15 * period))

    feasible = [name for name, (pre_need, post_need)
                in SLOW_PLACEMENT_MARGINS.items()
                if pre_seconds >= pre_need
                and post_seconds >= post_need]
    veto = None
    if kill_count < 1:
        veto = "no_kill"
    elif not feasible:
        veto = "insufficient_margin"
    if veto:
        codes.append(veto)
    else:
        if tier == "hot":
            score += 2
            codes.append("tier_hot")
        elif tier == "medium":
            score += 1
            codes.append("tier_medium")
        if is_final:
            score += 3
            codes.append("finale")
        if climax_aligned:
            score += 3
            codes.append("drop_aligned")
        if multi_kill:
            score += 2
            codes.append("multi_kill")
        if energy >= 0.75:
            score += 1
            codes.append("energy_high")
        elif energy < 0.35:
            score -= 1
            codes.append("energy_low")
        if bpm_value is None:
            codes.append("bpm_unknown")
        elif bpm_value <= 130.0:
            score += 1
            codes.append("bpm_fits_slow")
        elif bpm_value > 180.0:
            score -= 2
            codes.append("bpm_very_fast")
        elif bpm_value > 160.0:
            score -= 1
            codes.append("bpm_fast")
        if beat_offset is None:
            codes.append("beat_unknown")
        elif aligned(beat_offset):
            score += 2
            codes.append("beat_aligned")
        elif period and abs(beat_offset) >= 0.32 * period:
            score -= 2
            codes.append("beat_misaligned")
        else:
            codes.append("beat_offset_moderate")
        if aligned(downbeat_offset):
            score += 1
            codes.append("downbeat_aligned")
        if isinstance(motion, (int, float)) \
                and not isinstance(motion, bool):
            if motion >= 0.35:
                score += 1
                codes.append("motion_rich")
            elif motion < 0.12:
                score -= 1
                codes.append("motion_sparse")
    applied = veto is None  # fix75: pre-kill slow on every kill shot (score only ranks depth/placement)
    if veto is None and not applied:
        codes.append("score_below_threshold")

    placement = None
    if applied:
        # Placement: "kill" is the default; a busy approach, a
        # long linger tail, or the dip minimum landing on a
        # beat / downbeat can move it.  Ties keep the earlier
        # (more kill-centred) candidate.
        placement_scores = {"kill": 2, "pre_kill": 0,
                            "post_linger": 0}
        placement_codes = {}
        if highlight:
            placement_scores["kill"] += 4
            placement_codes["kill"] = "placement_kill_highlight"
        if isinstance(motion, (int, float)) \
                and not isinstance(motion, bool) and motion >= 0.55 \
                and not highlight:
            placement_scores["pre_kill"] += 3
            placement_codes["pre_kill"] = "placement_pre_approach"
        if post_seconds >= 3.4 and not highlight and (
                tier == "medium"
                or (isinstance(motion, (int, float))
                    and not isinstance(motion, bool)
                    and motion < 0.20)):
            placement_scores["post_linger"] += 3
            placement_codes["post_linger"] = "placement_post_linger"
        for name, offset in SLOW_PLACEMENTS.items():
            if kill_output_frame is None:
                break
            anchor = kill_output_frame + int(round(offset * FPS))
            if aligned(_nearest_offset_seconds(downbeat_frames,
                                               anchor)):
                placement_scores[name] += 3
                placement_codes[name] = \
                    "placement_anchor_on_downbeat"
            elif aligned(_nearest_offset_seconds(beat_frames,
                                                 anchor)):
                placement_scores[name] += 2
                placement_codes[name] = "placement_anchor_on_beat"
        placement = max(
            (name for name in ("kill", "pre_kill", "post_linger")
             if name in feasible),
            key=lambda name: placement_scores[name])
        if placement in placement_codes:
            codes.append(placement_codes[placement])
    offset = SLOW_PLACEMENTS[placement] if placement else None
    effective_min_speed = min_speed
    if applied and placement != "kill" and min_speed is not None:
        effective_min_speed = max(min_speed, SLOW_OFF_KILL_MIN_SPEED)
    labels = "／".join(SLOW_REASON_LABELS[code] for code in codes)
    if applied:
        reason = (f"スローあり（{SLOW_PLACEMENT_LABELS[placement]}"
                  f"・最低{effective_min_speed:.2f}倍）：{labels}"
                  f"／スコア{score}")
    else:
        reason = (f"スローなし（通常速度）：{labels}"
                  f"／スコア{score}（必要{SLOW_MIN_SCORE}）")
    return {
        "applied": applied,
        "placement": placement,
        "anchor_offset_seconds": offset,
        "anchor_frame": (int(round(pre_seconds * FPS
                                   + offset * FPS))
                         if placement else None),
        "min_speed": (round(float(effective_min_speed), 4)
                      if applied
                      and effective_min_speed is not None else None),
        "score": score,
        "codes": codes,
        "reason": reason[:240],
        "bpm": round(bpm_value, 3) if bpm_value is not None else None,
        "beat_offset_seconds": (round(beat_offset, 4)
                                if beat_offset is not None else None),
        "pre_seconds": round(float(pre_seconds), 4),
        "post_seconds": round(float(post_seconds), 4),
    }


def _slow_not_applied(judgment, code):
    """Downgrade an applied judgment to normal speed, with reason."""
    out = dict(judgment)
    out["applied"] = False
    out["placement"] = None
    out["anchor_offset_seconds"] = None
    out["anchor_frame"] = None
    out["min_speed"] = None
    out["codes"] = list(judgment["codes"]) + [code]
    labels = "／".join(SLOW_REASON_LABELS[c] for c in out["codes"])
    out["reason"] = (f"スローなし（通常速度）：{labels}"
                     f"／スコア{out['score']}"
                     f"（必要{SLOW_MIN_SCORE}）")[:240]
    return out


# Accent selection (fix44, Aimin 2026-12-13: do not stack every
# effect; pick the best ones for the music).  The unified grade,
# base glow/haze and the scene transition are the constant base
# look and do not count.  The accents -- slow, beat zoom, kill
# callout, music duck, glow kill-boost -- compete for a small
# budget scored from BPM / energy / tier / scene importance:
# quiet shots keep one accent, medium/hot keep at most two.
# The choice (and what was dropped) is recorded in
# presentation["selection"] so the plan shows why.
# One main accent per shot (finale may carry two).
ACCENT_BUDGET = {"quiet": 1, "medium": 1, "hot": 1}
ACCENT_LABELS = {"slow": "スロー", "zoom": "ビートズーム",
                 "callout": "キル表示", "duck": "音楽ダック",
                 "glow_boost": "グロー強調"}


def _select_accents(pres, row, *, tier, energy, highlight,
                    kill_count):
    """Prune pres accents to the budget; record the selection."""
    bpm = row.get("bpm")
    try:
        bpm = float(bpm) if bpm is not None else None
    except (TypeError, ValueError):
        bpm = None
    scores = {}
    if "speed" in pres:
        judgment = pres.get("slow_judgment") or {}
        scores["slow"] = 2.0 + 0.3 * float(judgment.get("score") or 0)
    if "beat_motion" in pres:
        # Zoom punch fits fast, high-energy section boundaries;
        # on slow music the slow dip already carries the moment.
        scores["zoom"] = (1.0 + energy
                          + (0.6 if bpm and bpm >= 165 else 0.0)
                          + (0.4 if row.get("climax_aligned") else 0.0))
    if "callout" in pres:
        scores["callout"] = (1.5 + (0.5 if kill_count >= 2 else 0.0)
                             + (0.3 if row.get("is_final") else 0.0))
    events = pres.get("audio_events") or []
    if any(e.get("depth", 0) > 0.01 or e.get("stop") for e in events):
        # A finale/drop stop is the musical punctuation itself;
        # it outranks zoom/glow so it is never pruned away.
        depth = max(e.get("depth", 0) for e in events)
        scores["duck"] = (0.4 + 2.0 * depth + 0.5 * energy
                          + (1.6 if any(e.get("stop") for e in events)
                             else 0.0))
    glow = pres.get("glow") or {}
    if glow.get("kill_boost", 0) > 0.01:
        scores["glow_boost"] = 0.7 + 0.5 * energy \
            + (1.4 if highlight else 0.0)  # fix50 skill emphasis wins budget
    budget = 2 if row.get("is_final") else ACCENT_BUDGET.get(tier, 1)
    # fix56 rotation (perfect-10: never the same hero pattern on
    # consecutive shots).  build_presentation is called per shot
    # without the previous shot's choice (auto_judgment owns the
    # sequence and is outside this module), so rotation is
    # deterministic by shot index: the preferred hero cycles
    # slow -> zoom -> duck and gets a bounded bonus, the
    # previous shot's preferred hero a bounded penalty.  The
    # finale is exempt -- it keeps the strongest landing.  This
    # only reorders close scores; a clearly stronger accent
    # (e.g. a judged deep slow) still wins.
    if not row.get("is_final"):
        try:
            index = int(row.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        rotation = ("slow", "zoom", "duck")
        preferred = rotation[index % len(rotation)]
        previous = rotation[(index - 1) % len(rotation)]
        if preferred in scores:
            scores[preferred] += 0.60
        if previous in scores and previous != preferred:
            scores[previous] -= 0.60
    ranked = sorted(scores, key=lambda name: (-scores[name], name))
    # fix48: the victim name-plate is the kill marker, not an
    # accent competing for the budget (1610 had no marker at
    # all).  It is always kept; other accents share the budget.
    chosen = ranked[:budget]
    if "callout" in scores and "callout" not in chosen:
        chosen.append("callout")
    # fix50: skill emphasis on highlight/finale -- glow boost
    # is kept outside the budget like the name-plate, so the
    # skill moment actually stands (Aimin 2026-12-13).
    # fix54: kill flash lands on every kill, outside budget.
    if "glow_boost" in scores and "glow_boost" not in chosen:
        chosen.append("glow_boost")
    # fix75: pre-kill slow is base vocabulary on every kill.
    if "slow" in scores and "slow" not in chosen:
        chosen.append("slow")
    # fix63 (janetto LTK FINALE reference, Aimin 2026-12-14:
    # wide shot vs skill-moment push-in contrast): on medium /
    # hot / highlight kill shots the zoom punch is base
    # vocabulary like the glow boost, not an accent competing
    # with slow/duck -- before this the finale (the shot that
    # most needs the punch) always dropped it to slow+duck.
    # The renderer shape is a Gaussian centred on each kill
    # (sigma 0.075s, peak <=5%), so it rises smoothly over
    # ~150ms with no single-frame step; quiet shots keep the
    # old competition, staying wide as the contrast base.
    if "zoom" in scores and "zoom" not in chosen \
            and (highlight or tier in ("medium", "hot")):
        chosen.append("zoom")
    dropped = [name for name in ranked if name not in chosen]
    for name in dropped:
        if name == "slow":
            pres.pop("speed", None)
            pres["slow_judgment"] = _slow_not_applied(
                pres["slow_judgment"], "accent_budget")
        elif name == "zoom":
            pres.pop("beat_motion", None)
        elif name == "callout":
            pres.pop("callout", None)
        elif name == "duck":
            for event in pres.get("audio_events") or []:
                event["depth"] = 0.0
                event["stop"] = False
        elif name == "glow_boost" and "glow" in pres:
            pres["glow"]["kill_boost"] = 0.0
    reason = "／".join(ACCENT_LABELS[name] for name in chosen) \
        or "アクセントなし"
    pres["selection"] = {
        # Callout marker sits outside the accent budget.
        "budget": max(budget, len(chosen)),
        "chosen": chosen,
        "dropped": dropped,
        "reason": (f"音楽と場面から主役は{reason}を選択"
                   f"（最大{budget}個、詰め込みなし）")[:240],
    }
    return pres


def build_presentation(shot, row, beat_frames=(), *, grade_name=None,
                       transition=None, callout_scale=None,
                       downbeat_frames=(), aa_intervals=None,
                       ai_lut=None, ai_punch=None,
                       ai_slow_min_speed=None,
                       ai_transition_seconds=None,
                       ai_bloom_opacity=None, ai_shake=None,
                       ai_flash_brightness=None,
                       ai_beat_accent=None):
    """Presentation dict for one judged shot (auto mode only).

    ``aa_intervals`` (fix64, default None = unchanged behaviour):
    planner-supplied AA/skill action intervals in shot-local
    output seconds -- see normalize_aa_intervals for the exact
    contract.  When the argument is None, a planner-recorded
    ``shot["aa_intervals"]`` in the same contract is honoured, so
    either integration route works; an explicit argument wins.
    """
    tier = row.get("tier", "medium")
    energy = _clamp(row.get("energy", 0.5), 0.0, 1.0)
    index = int(row.get("index", 0))
    # Music structure: the energy curve scales every family, so
    # quiet sections stay quiet and the climax hits at full power.
    structure = (0.55 + 0.65 * energy) * PRESENTATION_INTENSITY["structure"]
    factor = _clamp(TIER_FACTOR.get(tier, 0.7) * structure, 0.0, 1.25)
    motion = row.get("motion")
    if isinstance(motion, (int, float)) and not isinstance(motion, bool):
        # PySceneDetect activity: busy footage needs less added
        # motion, calm footage can take a little more presentation.
        factor = _clamp(factor * (1.08 - 0.28 * _clamp(motion, 0, 1)),
                        0.0, 1.25)
    n_frames = int(shot["output_end"]) - int(shot["output_start"])
    events = [e for e in shot.get("events") or [] if isinstance(e, dict)]
    kill_frames = [int(e["output_frame"]) - int(shot["output_start"])
                   for e in events
                   if e.get("role") == "kill"
                   and isinstance(e.get("output_frame"), int)]
    anchor = shot.get("anchor_output")
    anchor_frame = (int(anchor) - int(shot["output_start"])
                    if isinstance(anchor, int) else
                    kill_frames[0] if kill_frames else n_frames // 2)

    pres = {"tier": tier, "energy": round(energy, 4),
            "factor": round(factor, 4)}

    # 1. Deep selective slow, judged per shot (fix35-D): only
    # where BPM / beat placement / scene fit, at the placement
    # (pre-kill / kill / linger) that fits; otherwise normal
    # speed with every other family kept.  The finale /
    # multi-kill final kill is the reference kill (earlier kills
    # in the shot are not slowed) and gets the deepest dip.
    highlight = bool(row.get("is_final") or row.get("multi_kill")
                     or len(kill_frames) >= 2)
    # fix82 skillshot emphasis: planner AA/skill intervals are
    # the skill-action signal (no skillshot flag exists in the
    # event data).  Their presence deepens the slow dip a step
    # and lifts the impact table below; DeepSeek's SKILLSHOT /
    # multi-kill text and step flashes are NOT adopted (kill
    # text abolished, steps flicker).
    aa_source = aa_intervals if aa_intervals is not None \
        else shot.get("aa_intervals")
    skill_action = bool(normalize_aa_intervals(
        aa_source, n_frames / FPS))
    if highlight and kill_frames:
        ramp_at = kill_frames[-1]
    elif kill_frames:
        ramp_at = kill_frames[0]
    else:
        ramp_at = anchor_frame
    if highlight:
        min_speed = SLOW_MIN_SPEED["finale"]
    elif tier in SLOW_MIN_SPEED:
        min_speed = SLOW_MIN_SPEED[tier]
    else:
        min_speed = SLOW_MIN_SPEED.get(tier, SLOW_MIN_SPEED["medium"])
    # fix75 music-linked depth: hot energy deeper, quiet shallower.
    min_speed = _clamp(min_speed + (0.5 - energy) * 0.20, 0.40, 0.80)
    # fix79: local-AI slow depth replaces the rule depth
    # (already bounded 0.40-0.80 by the schema validator).
    if isinstance(ai_slow_min_speed, (int, float)) \
            and not isinstance(ai_slow_min_speed, bool):
        min_speed = _clamp(float(ai_slow_min_speed), 0.40, 0.80)
    if highlight:
        min_speed = min(min_speed, 0.45)
    elif skill_action:
        # DeepSeek proposed 0.42; 0.50 keeps the skill readable
        # inside the established 0.40-0.80 slow bounds.
        min_speed = min(min_speed, 0.50)
    judgment = judge_slow_motion(
        tier=tier, energy=energy, motion=motion, bpm=row.get("bpm"),
        beat_frames=beat_frames, downbeat_frames=downbeat_frames,
        kill_output_frame=(int(shot["output_start"]) + ramp_at
                           if kill_frames else None),
        kill_count=len(kill_frames),
        pre_seconds=ramp_at / FPS,
        post_seconds=(n_frames - ramp_at) / FPS,
        is_final=bool(row.get("is_final")),
        climax_aligned=bool(row.get("climax_aligned")),
        multi_kill=bool(row.get("multi_kill")
                        or len(kill_frames) >= 2),
        min_speed=min_speed)
    if judgment["applied"] \
            and PRESENTATION_INTENSITY["speed"] <= 0.01:
        judgment = _slow_not_applied(judgment, "intensity_off")
    if judgment["applied"]:
        # fix56: nearest neighbouring kill in this shot; a gap
        # under 2s shortens the landing afterglow (see
        # speed_breakpoints) so the next kill is not buried.
        gaps = [abs(frame - ramp_at) / FPS
                for frame in kill_frames if frame != ramp_at]
        points = speed_breakpoints(
            n_frames, ramp_at, PRESENTATION_INTENSITY["speed"],
            min_speed=judgment["min_speed"],
            min_offset_seconds=judgment["anchor_offset_seconds"],
            neighbour_kill_gap_seconds=min(gaps) if gaps else None)
        if points:
            pres["speed"] = {
                "breakpoints": points,
                "kill_frame": ramp_at,
                "placement": judgment["placement"],
                "anchor_frame": judgment["anchor_frame"],
                "anchor_offset_seconds":
                    judgment["anchor_offset_seconds"],
            }
        else:
            judgment = _slow_not_applied(judgment,
                                         "profile_unavailable")
    pres["slow_judgment"] = judgment
    slow_anchor_frame = (judgment["anchor_frame"]
                         if judgment["applied"]
                         else ramp_at
                         + int(SLOW_MIN_OFFSET_SECONDS * FPS))

    # 3. Unified colour grade: identical on every scene, never
    # scaled by tier/energy (the references keep one grade for
    # the whole montage; grade_name from the AI layer is accepted
    # for compatibility and ignored).  Render applies it in the
    # base chain; it is recorded here so the plan is explicit.
    if PRESENTATION_INTENSITY["grade"] > 0.01:
        pres["grade"] = {
            "name": UNIFIED_GRADE["name"],
            "hue": UNIFIED_GRADE["hue"],
            "saturation": UNIFIED_GRADE["saturation"],
            "contrast": UNIFIED_GRADE["contrast"],
            "balance": list(UNIFIED_GRADE["balance"]),
        }

    # 3b. Highlight glow + bright haze (replaces the dark
    # vignette): a constant soft screen-blend of the blurred
    # highlights, slightly stronger just after the kill and
    # decaying over ~0.8s.  Haze brightens the frame edges.
    glow_factor = PRESENTATION_INTENSITY["glow"]
    if glow_factor > 0.01:
        boost_factor = _clamp(factor, 0.0, 1.0)
        if highlight:
            boost_factor = max(boost_factor, 0.9)
        # fix87 bloom: AI bloom_opacity (0.05-0.30) maps to the
        # existing thresholded-highlight screen blend, never a
        # whole-frame wash (DeepSeek 0.22 full-frame would fog).
        bloom_base = 0.065
        bloom_boost = 0.13 if highlight else 0.10
        if isinstance(ai_bloom_opacity, (int, float)) \
                and not isinstance(ai_bloom_opacity, bool):
            bloom = _clamp(float(ai_bloom_opacity), 0.05, 0.30)
            bloom_base = 0.02 + 0.30 * bloom
            bloom_boost = 0.05 + 0.45 * bloom
        pres["glow"] = {
            "base": round(bloom_base * glow_factor, 4),
            "kill_boost": round(bloom_boost * glow_factor * boost_factor, 4),
            # Linger through the slow exit on highlighted shots
            # instead of decaying before the dip bottoms out.
            "decay_seconds": 1.5 if highlight else
                             1.2 if tier == "hot" else 0.8,
            # fix43: 0.23 -> 0.17 (0026 white-washed, luminance 0.36-0.39;
            # fix38 raised 0.14 -> 0.23 for 19:00 corners/centre
            # 0.80-0.99 vs reference 1.18-1.40 bright haze).
            # fix53b (2113 harsh review): corners/centre measured
            # 0.69-0.77 -- the SOURCE frame is corner-dark (replay-
            # only had haze forced to 0 and measured 0.69; normal
            # at haze 0.12 measured 0.77).  The backward vignette
            # is a neutral multiplicative corner lift, not the
            # brown fog (that was glow screen-blend + warm grade,
            # both already cut).  Weakening it darkens corners
            # further, so raise it: 0.15 -> angle 0.343, which on
            # 2113 replay-only frames lifts mean corners/centre
            # 0.75 -> ~0.90 (reference 1.18-1.40) with only
            # ~+0.02 mean luminance.
            "haze": 0.15,
        }

    # 5. Beat-synced zoom/shake (smooth pulse, never a jump).
    bpm = row.get("bpm")
    period = None
    if bpm:
        try:
            period = 60.0 / float(bpm)
        except (TypeError, ValueError, ZeroDivisionError):
            period = None
    if period is None and len(beat_frames) >= 2:
        diffs = [b - a for a, b in zip(beat_frames, beat_frames[1:])
                 if b > a]
        if diffs:
            period = sorted(diffs)[len(diffs) // 2] / FPS
    # Section boundaries only (drop / finale): one small zoom
    # punch, never per-beat motion and never shake -- shake
    # fights the camera-smoothness work directly.  The zoom peak
    # is phased onto the judged slow-motion minimum (fix35-D
    # placement; kill + 0.2s when slow does not apply), so the
    # closest framing and the slowest playback coincide; the
    # amount follows the slow depth, capped at 2%.
    # fix54 kill landing, unified (other-AI reviews: the kill
    # moment was the quietest part; no zoom punch/slow/flash
    # landed on it).  Every kill shot now carries a beat zoom
    # candidate; the accent budget still picks ONE main accent
    # per shot (slow on slow music, zoom punch on fast/hot,
    # glow flash kept on highlights), so landing exists on
    # every kill without stacking.  The zoom peak is phased
    # onto the kill frame itself (the planner puts the kill
    # 1 frame before the measured hit), not the slow minimum
    # 0.2s later, so picture and beat land together.
    # fix63: amounts up a step toward the janetto push-in
    # (renderer cap 0.05 is the ceiling; a bigger punch needs
    # a production_render change, not a plan value), and the
    # punch no longer needs a known BPM -- the renderer
    # phases the Gaussian on the kill event times, period /
    # phase are the plan record, so an unknown tempo records
    # a neutral 0.5s instead of dropping the punch entirely.
    zoom = (0.05 if highlight or tier == "hot" else
            0.045 if tier == "medium" else 0.03) \
        * PRESENTATION_INTENSITY["beat_motion"]
    # fix79: AI punch (0-0.11 impact zoom) drives the beat
    # punch too, capped at the renderer 0.05.
    if isinstance(ai_punch, (int, float)) \
            and not isinstance(ai_punch, bool):
        zoom = min(0.05, _clamp(float(ai_punch), 0.0, 0.11))
    if zoom > 0.001 and kill_frames:
        if not period or not 0.25 <= period <= 2.0:
            period = 0.5
        phase = beat_phase_seconds(
            beat_frames,
            int(shot["output_start"]) + anchor_frame, period)
        if phase is None:
            phase = round((anchor_frame / FPS) % period, 4)
        pres["beat_motion"] = {
            "period": round(period, 4),
            "phase": phase,
            "zoom": round(min(0.05, zoom), 4),
            "shake_px": 0.0,
        }

    # 5b. fix64 impact envelope: saturation/contrast/glow/zoom/
    # vignette hill on the kill (and AA) moment only.  Base
    # vocabulary like the glow boost and the fix63 zoom -- it
    # does not compete in the accent budget, and the renderer
    # uses it INSTEAD of the beat_motion Gaussian zoom, the
    # accent brightness pulse and the glow step pulse, so the
    # moment gets one coherent hill instead of stacked pulses.
    impact = build_impact(
        tier,
        highlight=highlight or (skill_action
                                and tier in ("medium", "hot")),
                          aa_intervals=aa_source,
                          duration_seconds=n_frames / FPS)
    if impact and isinstance(ai_punch, (int, float)) \
            and not isinstance(ai_punch, bool):
        impact["zoom"] = round(
            _clamp(float(ai_punch), 0.0, 0.11), 4)
    # fix87 flash: AI flash_brightness (0.30-0.65) maps to a
    # smooth-hill brightness peak 0.05-0.10, never a step.
    if impact and isinstance(ai_flash_brightness, (int, float)) \
            and not isinstance(ai_flash_brightness, bool):
        flash = _clamp(float(ai_flash_brightness), 0.30, 0.65)
        impact["brightness_boost"] = round(
            0.05 + (flash - 0.30) / 0.35 * 0.05, 4)
    # fix88 音ハメ: AI beat_accent (0-1) scales how hard the
    # accent lands.  On-downbeat kills hit at up to 1.3x
    # (inside every cap), between-beat kills soften to 0.7x
    # so nothing accents off-beat.  None = unchanged.
    if isinstance(ai_beat_accent, (int, float)) \
            and not isinstance(ai_beat_accent, bool):
        accent = _clamp(float(ai_beat_accent), 0.0, 1.0)
        pres["beat_accent"] = round(accent, 4)
        scale = 0.7 + 0.6 * accent
        if impact:
            impact["brightness_boost"] = round(_clamp(
                impact["brightness_boost"] * scale, 0.0, 0.10), 4)
            impact["saturation_boost"] = round(_clamp(
                impact["saturation_boost"] * scale, 0.0, 0.6), 4)
        beat = pres.get("beat_motion")
        if isinstance(beat, dict):
            beat["zoom"] = round(min(
                0.05, beat.get("zoom", 0) * scale), 4)
    # fix87 shake scale: rule default by tier, AI overrides.
    # Renderer keeps the decaying 19Hz landing shake; DeepSeek
    # 100Hz/10px constant shake is not adopted (jerk/flicker).
    shake_scale = {"quiet": 0.5, "medium": 0.8,
                   "hot": 1.1}.get(tier, 0.8)
    if highlight:
        shake_scale = 1.3
    if isinstance(ai_shake, (int, float)) \
            and not isinstance(ai_shake, bool):
        shake_scale = _clamp(float(ai_shake), 0.0, 1.5)
    if kill_frames:
        pres["shake"] = {"scale": round(shake_scale, 4)}
    if impact and (kill_frames or impact["aa_moments"]):
        pres["impact"] = impact

    # 4. Kill callout: abolished in fix59 (intensity 0 above),
    # so this never runs in auto production.  The branch stays
    # only so the vocabulary shape is documented in one place.
    if PRESENTATION_INTENSITY["callout"] > 0.01 and kill_frames:
        # fix43: base size is 6% of frame height now, so the
        # scale centres on 1.0 instead of pushing past it.
        # fix54: KILL text was thin/small and unreadable over
        # terrain (Claude/Genspark); centre the scale above 1.
        # fix56: external proposals said abolish/minimise the
        # label; Aimin has not approved abolition, so it stays
        # but shrinks a step and moves to bottom-centre in the
        # renderer (away from the chat/HUD corner).
        scale = (0.95 + 0.20 * _clamp(factor, 0.0, 1.0)) \
            * PRESENTATION_INTENSITY["callout"]
        if callout_scale is not None:
            scale *= _clamp(callout_scale, 0.7, 1.4)
        pres["callout"] = {"scale": round(_clamp(scale, 0.5, 1.4), 3)}

    # 6. xfade transition into the NEXT shot.  It is rendered in
    # assemble() over the next shot's pre-roll (never over a kill,
    # which sits >=~1s into its shot) while preserving total
    # duration, so beat/kill timing does not move.
    # Cut-centred (analysis): fade/dissolve only, short.  Wipe
    # shapes stay renderable for old/manual plans but are never
    # auto-chosen (references use no shape transitions).
    if transition:
        chosen_transition = transition
    elif row.get("is_final"):
        chosen_transition = "dissolve"
    else:
        chosen_transition = TRANSITION_CYCLE[
            index % len(TRANSITION_CYCLE)]
    if chosen_transition in _TRANSITION_NAMES:
        duration = TRANSITION_SECONDS.get(
            tier, TRANSITION_SECONDS["medium"])
        # fix79: AI transition length, mosaic cap 0.15s.
        if isinstance(ai_transition_seconds, (int, float)) \
                and not isinstance(ai_transition_seconds, bool):
            duration = _clamp(
                float(ai_transition_seconds), 0.08, 0.15)
        pres["transition"] = {
            "name": chosen_transition,
            "duration": round(duration, 4),
        }
    # fix79: AI LUT choice recorded for the renderer; the
    # rule auto-select (fix71/75) stays the fallback.
    if ai_lut in ("warm", "greencut", "sun"):
        pres["lut"] = {"name": ai_lut}

    # 2. Music duck per kill (fix35: shallow; the references do
    # not stop the music).  A stop is only the final kill of the
    # finale or of a drop-aligned shot, capped at
    # MUSIC_DUCK_MAX_DEPTH; ordinary kills duck shallowly
    # (quiet: not at all).  Times are output-timeline seconds;
    # assemble() applies them to the music.  No kill SFX, ever.
    audio_events = []
    # Two kills on the same frame are one musical moment.
    unique_kills = list(dict.fromkeys(kill_frames))
    for position, frame in enumerate(unique_kills):
        last_kill = position == len(unique_kills) - 1
        stop = bool(last_kill and (row.get("is_final")
                                   or row.get("climax_aligned")))
        if stop:
            depth = MUSIC_DUCK_MAX_DEPTH
        elif highlight and last_kill:
            depth = MUSIC_DUCK_HIGHLIGHT_DEPTH
        else:
            depth = MUSIC_DUCK_DEPTH.get(tier, 0.12)
        audio_events.append({
            "time": round((int(shot["output_start"]) + frame) / FPS, 4),
            "stop": stop,
            "depth": round(_clamp(
                depth * PRESENTATION_INTENSITY["music_duck"],
                0.0, MUSIC_DUCK_MAX_DEPTH), 4),
            "sfx_volume": 0.0,  # kill SFX removed (Aimin 2026-12-12)
        })
    if audio_events:
        pres["audio_events"] = audio_events
    # fix44: keep only the best 1-2 accents for this music/scene.
    return _select_accents(pres, row, tier=tier, energy=energy,
                           highlight=highlight,
                           kill_count=len(unique_kills))


_PRESENTATION_KEYS = {"tier", "energy", "factor", "speed", "grade",
                      "glow", "beat_motion", "callout", "audio_events",
                      "transition", "slow_judgment", "selection",
                      "impact", "lut", "shake", "beat_accent"}
_TRANSITION_NAMES = set(TRANSITION_CYCLE) | {"smoothleft", "squeezeh"}


_SLOW_JUDGMENT_KEYS = {"applied", "placement",
                       "anchor_offset_seconds", "anchor_frame",
                       "min_speed", "score", "codes", "reason",
                       "bpm", "beat_offset_seconds",
                       "pre_seconds", "post_seconds"}


def _validate_slow_judgment(value):
    """Bounded validation for the recorded slow judgment."""
    if not isinstance(value, dict) \
            or set(value) != _SLOW_JUDGMENT_KEYS \
            or not isinstance(value["applied"], bool):
        raise PlanError("スロー判断の形式が不正です")
    applied = value["applied"]
    placement = value["placement"]
    if applied:
        if placement not in SLOW_PLACEMENTS:
            raise PlanError("スロー判断の配置が不正です")
    elif placement is not None:
        raise PlanError("スロー判断の配置が不正です")
    out = {"applied": applied, "placement": placement}
    for key, lo, hi in (("anchor_offset_seconds", -1.0, 1.2),
                        ("min_speed", 0.2, 0.95),
                        ("bpm", 30.0, 300.0),
                        ("beat_offset_seconds", -2.0, 2.0),
                        ("pre_seconds", 0.0, 30.0),
                        ("post_seconds", 0.0, 30.0)):
        item = value[key]
        if item is None:
            if applied and key in ("anchor_offset_seconds",
                                   "min_speed"):
                raise PlanError(f"スロー判断 {key} がありません")
            out[key] = None
            continue
        checked = number(item, f"スロー判断 {key}")
        if not lo <= checked <= hi:
            raise PlanError(f"スロー判断 {key} が範囲外です")
        out[key] = checked
    anchor_frame = value["anchor_frame"]
    if anchor_frame is None:
        if applied:
            raise PlanError("スロー判断 anchor_frame がありません")
        out["anchor_frame"] = None
    elif type(anchor_frame) is not int or anchor_frame < 0:
        raise PlanError("スロー判断 anchor_frame が不正です")
    else:
        out["anchor_frame"] = anchor_frame
    if type(value["score"]) is not int \
            or not -10 <= value["score"] <= 20:
        raise PlanError("スロー判断 score が不正です")
    out["score"] = value["score"]
    codes = value["codes"]
    if not isinstance(codes, list) or not 1 <= len(codes) <= 16 \
            or any(code not in SLOW_REASON_LABELS for code in codes):
        raise PlanError("スロー判断 codes が不正です")
    out["codes"] = list(codes)
    reason = value["reason"]
    if not isinstance(reason, str) or not 1 <= len(reason) <= 240:
        raise PlanError("スロー判断 reason が不正です")
    out["reason"] = reason
    # Keep the recorded key order stable for plan diffs.
    return {key: out[key] for key in (
        "applied", "placement", "anchor_offset_seconds",
        "anchor_frame", "min_speed", "score", "codes", "reason",
        "bpm", "beat_offset_seconds", "pre_seconds",
        "post_seconds")}


def validate_presentation(value):
    """Bounded validation for the style's presentation dict.

    Unknown keys or out-of-range numbers are PlanError, never
    silently rendered (same policy as effects)."""
    if not isinstance(value, dict) or not set(value) <= _PRESENTATION_KEYS:
        raise PlanError("演出（presentation）の形式が不正です")
    out = {}
    if "tier" in value:
        if value["tier"] not in TIER_FACTOR:
            raise PlanError("演出のtierが不正です")
        out["tier"] = value["tier"]
    if "beat_accent" in value:
        v = number(value["beat_accent"], "演出 beat_accent")
        if not 0 <= v <= 1:
            raise PlanError("演出 beat_accent が範囲外です")
        out["beat_accent"] = v
    for key, hi in (("energy", 1.0), ("factor", 1.5)):
        if key in value:
            v = number(value[key], f"演出 {key}")
            if not 0 <= v <= hi:
                raise PlanError(f"演出 {key} が範囲外です")
            out[key] = v
    if "speed" in value:
        speed = value["speed"]
        # Placement keys are fix35-D; old plans carry only the
        # breakpoints + kill frame and stay valid.
        if not isinstance(speed, dict) \
                or not {"breakpoints", "kill_frame"} <= set(speed) \
                or not set(speed) <= {"breakpoints", "kill_frame",
                                      "placement", "anchor_frame",
                                      "anchor_offset_seconds"}:
            raise PlanError("速度緩急の形式が不正です")
        points = speed["breakpoints"]
        if not isinstance(points, list) or not 2 <= len(points) <= 64:
            raise PlanError("速度緩急の区間数が不正です")
        checked = []
        for point in points:
            if not isinstance(point, list) or len(point) != 2 \
                    or any(type(v) is not int or v < 0 for v in point):
                raise PlanError("速度緩急の区間が不正です")
            if checked and (point[0] <= checked[-1][0]
                            or point[1] <= checked[-1][1]):
                raise PlanError("速度緩急の区間が単調ではありません")
            checked.append(list(point))
        if type(speed["kill_frame"]) is not int or speed["kill_frame"] < 0:
            raise PlanError("速度緩急のキル位置が不正です")
        checked_speed = {"breakpoints": checked,
                         "kill_frame": speed["kill_frame"]}
        if "placement" in speed:
            if speed["placement"] not in SLOW_PLACEMENTS:
                raise PlanError("速度緩急の配置が不正です")
            checked_speed["placement"] = speed["placement"]
        if "anchor_frame" in speed:
            if type(speed["anchor_frame"]) is not int \
                    or speed["anchor_frame"] < 0:
                raise PlanError("速度緩急の最低点位置が不正です")
            checked_speed["anchor_frame"] = speed["anchor_frame"]
        if "anchor_offset_seconds" in speed:
            offset = number(speed["anchor_offset_seconds"],
                            "速度緩急 anchor_offset_seconds")
            if not -1.0 <= offset <= 1.2:
                raise PlanError("速度緩急の最低点が範囲外です")
            checked_speed["anchor_offset_seconds"] = offset
        out["speed"] = checked_speed
    if "slow_judgment" in value:
        out["slow_judgment"] = _validate_slow_judgment(
            value["slow_judgment"])
    if "grade" in value:
        grade = value["grade"]
        if not isinstance(grade, dict) or set(grade) != {
                "name", "hue", "saturation", "contrast", "balance"}:
            raise PlanError("色味の形式が不正です")
        hue = number(grade["hue"], "色味 hue")
        sat = number(grade["saturation"], "色味 saturation")
        con = number(grade["contrast"], "色味 contrast")
        if not (-30 <= hue <= 30 and 0.7 <= sat <= 1.0
                and 0.8 <= con <= 1.3):
            raise PlanError("色味が範囲外です")
        balance = grade["balance"]
        if not isinstance(balance, list) or len(balance) != 3:
            raise PlanError("色味 balance が不正です")
        bal = [number(v, "色味 balance") for v in balance]
        if any(not -0.2 <= v <= 0.2 for v in bal):
            raise PlanError("色味 balance が範囲外です")
        # Old plans may carry cycled hues; never rotate hue again.
        out["grade"] = {"name": str(grade["name"])[:20], "hue": 0.0,
                        "saturation": sat, "contrast": con,
                        "balance": bal}
    if "glow" in value:
        glow = value["glow"]
        if not isinstance(glow, dict) or set(glow) != {
                "base", "kill_boost", "decay_seconds", "haze"}:
            raise PlanError("グローの形式が不正です")
        base = number(glow["base"], "グロー base")
        boost = number(glow["kill_boost"], "グロー kill_boost")
        decay = number(glow["decay_seconds"], "グロー decay")
        haze = number(glow["haze"], "グロー haze")
        if not (0 <= base <= 0.4 and 0 <= boost <= 0.25
                and 0.1 <= decay <= 3.0 and 0 <= haze <= 0.35):
            raise PlanError("グローが範囲外です")
        out["glow"] = {"base": base, "kill_boost": boost,
                       "decay_seconds": decay, "haze": haze}
    if "beat_motion" in value:
        beat = value["beat_motion"]
        if not isinstance(beat, dict) or set(beat) != {
                "period", "phase", "zoom", "shake_px"}:
            raise PlanError("ビート動きの形式が不正です")
        period = number(beat["period"], "ビート period")
        phase = number(beat["phase"], "ビート phase")
        zoom = number(beat["zoom"], "ビート zoom")
        shake = number(beat["shake_px"], "ビート shake")
        if not (0.25 <= period <= 2.0 and 0 <= phase <= 2.0
                and 0 <= zoom <= 0.08 and 0 <= shake <= 12):
            raise PlanError("ビート動きが範囲外です")
        # Old plans may carry shake; it is never rendered again.
        out["beat_motion"] = {"period": period, "phase": phase,
                              "zoom": min(zoom, 0.05),  # fix54 kill landing punch
                              "shake_px": 0.0}
    if "impact" in value:
        # fix64; absent in old plans, which stay valid unchanged.
        out["impact"] = _validate_impact(value["impact"])
    if "shake" in value:
        shake = value["shake"]
        if not isinstance(shake, dict) or set(shake) != {"scale"}:
            raise PlanError("シェイクの形式が不正です")
        scale = number(shake["scale"], "シェイク scale")
        if not 0 <= scale <= 1.5:
            raise PlanError("シェイク scale が範囲外です")
        out["shake"] = {"scale": scale}
    if "lut" in value:
        lut = value["lut"]
        if not isinstance(lut, dict) or set(lut) != {"name"} \
                or lut["name"] not in ("warm", "greencut", "sun"):
            raise PlanError("LUT選択の形式が不正です")
        out["lut"] = {"name": lut["name"]}
    if "callout" in value:
        callout = value["callout"]
        if not isinstance(callout, dict) or set(callout) != {"scale"}:
            raise PlanError("キル表示の形式が不正です")
        scale = number(callout["scale"], "キル表示 scale")
        if not 0 < scale <= 2.0:
            raise PlanError("キル表示 scale が範囲外です")
        out["callout"] = {"scale": scale}
    if "transition" in value:
        transition = value["transition"]
        if not isinstance(transition, dict) or set(transition) != {
                "name", "duration"}:
            raise PlanError("遷移の形式が不正です")
        duration = number(transition["duration"], "遷移 duration")
        # fix36-B: upper bound 0.45 -> 0.70 for the lengthened
        # scene transitions; old plans (<=0.45) stay valid and
        # are floored at assemble time.
        if not 0.05 <= duration <= 0.80:
            raise PlanError("遷移が範囲外です")
        # Old plans may carry geometric xfade names; they render
        # as a plain fade now instead of failing the production.
        name = transition["name"] if transition["name"] \
            in _TRANSITION_NAMES else "dissolve"
        out["transition"] = {"name": name, "duration": duration}
    if "audio_events" in value:
        events = value["audio_events"]
        if not isinstance(events, list) or len(events) > 64:
            raise PlanError("音の演出が不正です")
        checked = []
        for event in events:
            if not isinstance(event, dict) or set(event) != {
                    "time", "stop", "depth", "sfx_volume"}:
                raise PlanError("音の演出の形式が不正です")
            t = number(event["time"], "音の演出 time")
            depth = number(event["depth"], "音の演出 depth")
            number(event["sfx_volume"], "音の演出 sfx_volume")
            vol = 0.0  # old plans may carry a volume; never render SFX
            if t < 0 or not 0 <= depth <= 0.97 or not 0 <= vol <= 0.8 \
                    or not isinstance(event["stop"], bool):
                raise PlanError("音の演出が範囲外です")
            # Old plans may carry the deep pre-fix35 duck; it is
            # clamped to the shallow cap, never rendered as-is.
            depth = min(depth, MUSIC_DUCK_MAX_DEPTH)
            checked.append({"time": t, "stop": event["stop"],
                            "depth": depth, "sfx_volume": vol})
        out["audio_events"] = checked
    if "selection" in value:
        sel = value["selection"]
        if not isinstance(sel, dict) or set(sel) != {
                "budget", "chosen", "dropped", "reason"} \
                or type(sel["budget"]) is not int \
                or not 0 <= sel["budget"] <= 4 \
                or not isinstance(sel["chosen"], list) \
                or not isinstance(sel["dropped"], list) \
                or any(name not in ACCENT_LABELS
                       for name in sel["chosen"] + sel["dropped"]) \
                or len(sel["chosen"]) > sel["budget"]:
            raise PlanError("演出選択の形式が不正です")
        out["selection"] = {
            "budget": sel["budget"],
            "chosen": list(sel["chosen"]),
            "dropped": list(sel["dropped"]),
            "reason": str(sel["reason"])[:240]}
    return out
